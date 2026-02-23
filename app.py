from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Tuple

import pandas as pd
import streamlit as st
from sqlalchemy import create_engine, text

APP_TITLE = "Hipico Abril - Horarios Escuela"


# =========================
# Helpers: dates & time
# =========================
def parse_hhmm(s: str) -> time:
    return datetime.strptime(s.strip(), "%H:%M").time()


def fmt_hhmm(t: time) -> str:
    return t.strftime("%H:%M")


def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def daterange(d1: date, d2: date) -> List[date]:
    if d2 < d1:
        d1, d2 = d2, d1
    out: List[date] = []
    cur = d1
    while cur <= d2:
        out.append(cur)
        cur += timedelta(days=1)
    return out


def overlaps(a_start: time, a_dur: int, b_start: time, b_dur: int) -> bool:
    a0 = a_start.hour * 60 + a_start.minute
    a1 = a0 + a_dur
    b0 = b_start.hour * 60 + b_start.minute
    b1 = b0 + b_dur
    return not (a1 <= b0 or b1 <= a0)


def add_minutes(t: time, minutes: int) -> time:
    dt = datetime.combine(date.today(), t) + timedelta(minutes=minutes)
    return dt.time()


# =========================
# DB (PostgreSQL via SQLAlchemy)
# =========================
def get_engine():
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        st.error(
            "Falta configurar DATABASE_URL (PostgreSQL). "
            "En Render esto se configura en Environment Variables."
        )
        st.stop()

    # Algunos hosts devuelven postgres:// y SQLAlchemy prefiere postgresql://
    if db_url.startswith("postgres://"):
        db_url = db_url.replace("postgres://", "postgresql://", 1)

    return create_engine(db_url, pool_pre_ping=True)


def init_db(engine) -> None:
    ddl = """
    CREATE TABLE IF NOT EXISTS students (
        id SERIAL PRIMARY KEY,
        name TEXT NOT NULL,
        phone TEXT,
        notes TEXT,
        active BOOLEAN NOT NULL DEFAULT TRUE,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS fixed_slots (
        id SERIAL PRIMARY KEY,
        student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        dow INTEGER NOT NULL,              -- 0=Mon .. 6=Sun
        start_time TEXT NOT NULL,          -- 'HH:MM'
        duration_min INTEGER NOT NULL,
        lesson_type TEXT,
        horse TEXT,
        notes TEXT,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS exceptions (
        id SERIAL PRIMARY KEY,
        student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        ex_date DATE NOT NULL,
        action TEXT NOT NULL,              -- 'cancel' | 'add'
        start_time TEXT NOT NULL,
        duration_min INTEGER NOT NULL,
        lesson_type TEXT,
        horse TEXT,
        notes TEXT,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );

    CREATE TABLE IF NOT EXISTS absences (
        id SERIAL PRIMARY KEY,
        student_id INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
        start_date DATE NOT NULL,
        end_date DATE NOT NULL,
        reason TEXT,
        created_at TIMESTAMP NOT NULL DEFAULT NOW()
    );

    CREATE INDEX IF NOT EXISTS idx_fixed_slots_dow_time ON fixed_slots(dow, start_time);
    CREATE INDEX IF NOT EXISTS idx_exceptions_date ON exceptions(ex_date);
    CREATE INDEX IF NOT EXISTS idx_absences_range ON absences(start_date, end_date);
    """
    with engine.begin() as conn:
        conn.execute(text(ddl))


def q(engine, sql: str, params: dict | None = None) -> pd.DataFrame:
    with engine.begin() as conn:
        return pd.read_sql(text(sql), conn, params=params or {})


def exec1(engine, sql: str, params: dict | None = None) -> None:
    with engine.begin() as conn:
        conn.execute(text(sql), params or {})


def get_students(engine, active_only: bool = True) -> pd.DataFrame:
    if active_only:
        return q(engine, "SELECT * FROM students WHERE active=TRUE ORDER BY name;")
    return q(engine, "SELECT * FROM students ORDER BY active DESC, name;")


def student_label(row: pd.Series) -> str:
    status = "" if bool(row["active"]) else " (inactivo)"
    return f'{int(row["id"])} — {row["name"]}{status}'


def get_fixed_slots(engine) -> pd.DataFrame:
    return q(
        engine,
        """
        SELECT fs.*, s.name AS student_name
        FROM fixed_slots fs
        JOIN students s ON s.id = fs.student_id
        ORDER BY fs.dow, fs.start_time, s.name;
        """,
    )


def get_exceptions_between(engine, start: date, end: date) -> pd.DataFrame:
    return q(
        engine,
        """
        SELECT e.*, s.name AS student_name
        FROM exceptions e
        JOIN students s ON s.id = e.student_id
        WHERE e.ex_date BETWEEN :start AND :end
        ORDER BY e.ex_date, e.start_time, s.name;
        """,
        {"start": start, "end": end},
    )


def get_absences_overlapping(engine, start: date, end: date) -> pd.DataFrame:
    return q(
        engine,
        """
        SELECT a.*, s.name AS student_name
        FROM absences a
        JOIN students s ON s.id = a.student_id
        WHERE a.start_date <= :end AND a.end_date >= :start
        ORDER BY a.start_date, s.name;
        """,
        {"start": start, "end": end},
    )


# =========================
# Schedule rendering
# =========================
@dataclass(frozen=True)
class Occurrence:
    date: date
    start_time: time
    duration_min: int
    student_id: int
    student_name: str
    origin: str  # "fixed" | "extra"
    lesson_type: str = ""
    horse: str = ""
    notes: str = ""


def build_week_schedule(engine, ref_day: date) -> Tuple[pd.DataFrame, List[str]]:
    ws = week_start(ref_day)
    we = ws + timedelta(days=6)

    students = get_students(engine, active_only=False)[["id", "name", "active"]]
    students_map = {int(r["id"]): (r["name"], bool(r["active"])) for _, r in students.iterrows()}

    fixed = get_fixed_slots(engine)
    exc = get_exceptions_between(engine, ws, we)
    abs_df = get_absences_overlapping(engine, ws, we)

    absent_days_by_student: Dict[int, set[date]] = {}
    for _, r in abs_df.iterrows():
        sid = int(r["student_id"])
        for d in daterange(r["start_date"], r["end_date"]):
            if ws <= d <= we:
                absent_days_by_student.setdefault(sid, set()).add(d)

    occs: List[Occurrence] = []
    for _, r in fixed.iterrows():
        sid = int(r["student_id"])
        name, _active = students_map.get(sid, ("(Desconocido)", True))
        occ_date = ws + timedelta(days=int(r["dow"]))
        if occ_date in absent_days_by_student.get(sid, set()):
            continue
        occs.append(
            Occurrence(
                date=occ_date,
                start_time=parse_hhmm(r["start_time"]),
                duration_min=int(r["duration_min"]),
                student_id=sid,
                student_name=name,
                origin="fixed",
                lesson_type=(r["lesson_type"] or ""),
                horse=(r["horse"] or ""),
                notes=(r["notes"] or ""),
            )
        )

    cancels = exc[exc["action"] == "cancel"].copy()
    adds = exc[exc["action"] == "add"].copy()

    cancel_keys = set((int(r["student_id"]), r["ex_date"], r["start_time"]) for _, r in cancels.iterrows())
    occs = [o for o in occs if (o.student_id, o.date, fmt_hhmm(o.start_time)) not in cancel_keys]

    for _, r in adds.iterrows():
        sid = int(r["student_id"])
        name, _active = students_map.get(sid, ("(Desconocido)", True))
        d = r["ex_date"]
        if d in absent_days_by_student.get(sid, set()):
            continue
        occs.append(
            Occurrence(
                date=d,
                start_time=parse_hhmm(r["start_time"]),
                duration_min=int(r["duration_min"]),
                student_id=sid,
                student_name=name,
                origin="extra",
                lesson_type=(r["lesson_type"] or ""),
                horse=(r["horse"] or ""),
                notes=(r["notes"] or ""),
            )
        )

    occs.sort(key=lambda o: (o.date, o.start_time, o.student_name))

    warnings: List[str] = []
    by_day: Dict[date, List[Occurrence]] = {}
    for o in occs:
        by_day.setdefault(o.date, []).append(o)

    for d, items in by_day.items():
        for i in range(len(items)):
            for j in range(i + 1, len(items)):
                a, b = items[i], items[j]
                if overlaps(a.start_time, a.duration_min, b.start_time, b.duration_min):
                    warnings.append(
                        f"Colisión {d.isoformat()}: {a.student_name} ({fmt_hhmm(a.start_time)}-{fmt_hhmm(add_minutes(a.start_time, a.duration_min))}) "
                        f"se superpone con {b.student_name} ({fmt_hhmm(b.start_time)}-{fmt_hhmm(add_minutes(b.start_time, b.duration_min))})."
                    )

    rows = []
    for o in occs:
        end_t = add_minutes(o.start_time, o.duration_min)
        rows.append(
            {
                "Fecha": o.date.isoformat(),
                "Día": ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"][o.date.weekday()],
                "Inicio": fmt_hhmm(o.start_time),
                "Fin": fmt_hhmm(end_t),
                "Duración (min)": o.duration_min,
                "Alumno": o.student_name,
                "Tipo": o.lesson_type,
                "Caballo": o.horse,
                "Origen": "Fijo" if o.origin == "fixed" else "Extra",
                "Notas": o.notes,
            }
        )

    return pd.DataFrame(rows), warnings


def build_fixed_template_grid(engine, day_start: time, day_end: time, slot_min: int) -> pd.DataFrame:
    fixed = get_fixed_slots(engine)

    times = []
    cur = day_start
    while cur < day_end:
        times.append(fmt_hhmm(cur))
        cur = add_minutes(cur, slot_min)

    cols = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
    grid = pd.DataFrame({"Hora": times, **{c: [""] * len(times) for c in cols}})
    if fixed.empty:
        return grid

    fixed = fixed.copy()
    fixed["day"] = fixed["dow"].map(lambda x: cols[int(x)])

    cell_map: Dict[str, List[str]] = {}
    for _, r in fixed.iterrows():
        key = f'{r["day"]}@{r["start_time"]}'
        label = f'{r["student_name"]}'
        if r.get("lesson_type"):
            label += f' ({r["lesson_type"]})'
        cell_map.setdefault(key, []).append(label)

    for i, t_str in enumerate(times):
        for dn in cols:
            key = f"{dn}@{t_str}"
            if key in cell_map:
                grid.at[i, dn] = " | ".join(cell_map[key])

    return grid


# =========================
# UI
# =========================
st.set_page_config(page_title=APP_TITLE, layout="wide")
st.title(APP_TITLE)

engine = get_engine()
init_db(engine)

with st.sidebar:
    st.header("Grilla de horarios")
    day_start_str = st.text_input("Inicio día (HH:MM)", value="08:00")
    day_end_str = st.text_input("Fin día (HH:MM)", value="20:00")
    slot_min = st.number_input("Intervalo (min)", min_value=10, max_value=120, value=30, step=5)

    try:
        day_start_t = parse_hhmm(day_start_str)
        day_end_t = parse_hhmm(day_end_str)
        if day_end_t <= day_start_t:
            st.warning("⚠️ 'Fin día' debe ser mayor que 'Inicio día'.")
    except Exception:
        st.warning("⚠️ Hora inválida. Usá HH:MM.")
        day_start_t = time(8, 0)
        day_end_t = time(20, 0)

    page = st.radio("Sección", ["Alumnos", "Semana tipo (fija)", "Excepciones", "Semana específica"], index=3)


# ============ ALUMNOS ============
if page == "Alumnos":
    st.subheader("Alumnos")
    students_all = get_students(engine, active_only=False)

    left, right = st.columns([1, 1], gap="large")

    with left:
        st.markdown("### Crear alumno")
        with st.form("create_student"):
            name = st.text_input("Nombre *")
            phone = st.text_input("Teléfono")
            notes = st.text_area("Notas")
            submitted = st.form_submit_button("Crear")
        if submitted:
            if not name.strip():
                st.error("El nombre es obligatorio.")
            else:
                exec1(
                    engine,
                    "INSERT INTO students(name, phone, notes, active) VALUES(:n,:p,:no,TRUE);",
                    {"n": name.strip(), "p": phone.strip(), "no": notes.strip()},
                )
                st.success("Alumno creado.")
                st.rerun()

    with right:
        st.markdown("### Editar / activar / desactivar")
        if students_all.empty:
            st.info("Todavía no hay alumnos.")
        else:
            options = [student_label(r) for _, r in students_all.iterrows()]
            sel = st.selectbox("Seleccionar", options)
            sid = int(sel.split("—")[0].strip())
            row = students_all[students_all["id"] == sid].iloc[0]

            with st.form("edit_student"):
                ename = st.text_input("Nombre", value=row["name"])
                ephone = st.text_input("Teléfono", value=(row["phone"] or ""))
                enotes = st.text_area("Notas", value=(row["notes"] or ""))
                eactive = st.checkbox("Activo", value=bool(row["active"]))
                c1, c2 = st.columns(2)
                save = c1.form_submit_button("Guardar cambios")
                delete = c2.form_submit_button("Eliminar alumno (borra horarios)")

            if save:
                exec1(
                    engine,
                    "UPDATE students SET name=:n, phone=:p, notes=:no, active=:a WHERE id=:id;",
                    {"n": ename.strip(), "p": ephone.strip(), "no": enotes.strip(), "a": bool(eactive), "id": sid},
                )
                st.success("Cambios guardados.")
                st.rerun()

            if delete:
                exec1(engine, "DELETE FROM students WHERE id=:id;", {"id": sid})
                st.success("Alumno eliminado.")
                st.rerun()

    st.markdown("### Listado")
    st.dataframe(students_all[["id", "name", "phone", "active", "notes"]], use_container_width=True)


# ============ SEMANA TIPO ============
elif page == "Semana tipo (fija)":
    st.subheader("Semana tipo (horario fijo)")
    students_active = get_students(engine, active_only=True)
    if students_active.empty:
        st.info("Primero creá al menos un alumno en **Alumnos**.")
        st.stop()

    st.markdown("### Grilla (informativa)")
    st.dataframe(build_fixed_template_grid(engine, day_start_t, day_end_t, int(slot_min)), use_container_width=True, height=500)

    st.markdown("---")
    fixed_df = get_fixed_slots(engine)
    tabs = st.tabs(["Agregar", "Editar/Borrar", "Listado"])

    with tabs[0]:
        with st.form("add_fixed"):
            sopt = st.selectbox("Alumno", [student_label(r) for _, r in students_active.iterrows()])
            student_id = int(sopt.split("—")[0].strip())
            dow = st.selectbox("Día", ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"])
            dow_idx = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"].index(dow)
            start_time = st.text_input("Hora inicio (HH:MM)", value="18:00")
            duration = st.number_input("Duración (min)", min_value=15, max_value=240, value=60, step=15)
            lesson_type = st.text_input("Tipo (opcional)", value="")
            horse = st.text_input("Caballo (opcional)", value="")
            notes = st.text_area("Notas (opcional)", value="")
            ok = st.form_submit_button("Agregar horario fijo")

        if ok:
            parse_hhmm(start_time)
            exec1(
                engine,
                """
                INSERT INTO fixed_slots(student_id, dow, start_time, duration_min, lesson_type, horse, notes)
                VALUES(:sid,:dow,:st,:dur,:lt,:h,:no);
                """,
                {
                    "sid": student_id,
                    "dow": dow_idx,
                    "st": start_time.strip(),
                    "dur": int(duration),
                    "lt": lesson_type.strip(),
                    "h": horse.strip(),
                    "no": notes.strip(),
                },
            )
            st.success("Horario fijo agregado.")
            st.rerun()

    with tabs[1]:
        fixed_df = get_fixed_slots(engine)
        if fixed_df.empty:
            st.info("No hay horarios fijos.")
        else:
            day_names = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
            fixed_df = fixed_df.copy()
            fixed_df["_label"] = fixed_df.apply(
                lambda r: f'#{int(r["id"])} — {day_names[int(r["dow"])]} {r["start_time"]} ({int(r["duration_min"])}m) — {r["student_name"]}',
                axis=1,
            )
            sel = st.selectbox("Seleccionar", fixed_df["_label"].tolist())
            fid = int(sel.split("—")[0].replace("#", "").strip())
            row = fixed_df[fixed_df["id"] == fid].iloc[0]

            with st.form("edit_fixed"):
                sopt = st.selectbox("Alumno", [student_label(r) for _, r in students_active.iterrows()])
                student_id = int(sopt.split("—")[0].strip())
                dow = st.selectbox(
                    "Día",
                    ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"],
                    index=int(row["dow"]),
                )
                dow_idx = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"].index(dow)
                start_time = st.text_input("Hora inicio (HH:MM)", value=row["start_time"])
                duration = st.number_input("Duración (min)", min_value=15, max_value=240, value=int(row["duration_min"]), step=15)
                lesson_type = st.text_input("Tipo", value=(row["lesson_type"] or ""))
                horse = st.text_input("Caballo", value=(row["horse"] or ""))
                notes = st.text_area("Notas", value=(row["notes"] or ""))
                c1, c2 = st.columns(2)
                save = c1.form_submit_button("Guardar")
                delete = c2.form_submit_button("Borrar")

            if save:
                parse_hhmm(start_time)
                exec1(
                    engine,
                    """
                    UPDATE fixed_slots
                    SET student_id=:sid, dow=:dow, start_time=:st, duration_min=:dur, lesson_type=:lt, horse=:h, notes=:no
                    WHERE id=:id;
                    """,
                    {
                        "sid": student_id,
                        "dow": dow_idx,
                        "st": start_time.strip(),
                        "dur": int(duration),
                        "lt": lesson_type.strip(),
                        "h": horse.strip(),
                        "no": notes.strip(),
                        "id": fid,
                    },
                )
                st.success("Actualizado.")
                st.rerun()

            if delete:
                exec1(engine, "DELETE FROM fixed_slots WHERE id=:id;", {"id": fid})
                st.success("Borrado.")
                st.rerun()

    with tabs[2]:
        fixed_df = get_fixed_slots(engine)
        if fixed_df.empty:
            st.info("No hay horarios fijos.")
        else:
            fixed_view = fixed_df.copy()
            fixed_view["Día"] = fixed_view["dow"].map({0: "Lun", 1: "Mar", 2: "Mié", 3: "Jue", 4: "Vie", 5: "Sáb", 6: "Dom"})
            st.dataframe(
                fixed_view[["id", "student_name", "Día", "start_time", "duration_min", "lesson_type", "horse", "notes"]],
                use_container_width=True,
            )


# ============ EXCEPCIONES ============
elif page == "Excepciones":
    st.subheader("Excepciones")
    students_active = get_students(engine, active_only=True)
    if students_active.empty:
        st.info("Primero creá al menos un alumno.")
        st.stop()

    sopt = st.selectbox("Alumno", [student_label(r) for _, r in students_active.iterrows()])
    student_id = int(sopt.split("—")[0].strip())

    tab1, tab2, tab3 = st.tabs(["Puntual", "Reprogramación", "Vacaciones"])

    with tab1:
        c1, c2 = st.columns(2)
        with c1:
            st.markdown("**No viene (cancelar puntual)**")
            with st.form("ex_cancel"):
                ex_date = st.date_input("Fecha", value=date.today(), key="cancel_date")
                start_time = st.text_input("Hora inicio (HH:MM)", value="18:00", key="cancel_time")
                duration = st.number_input("Duración (min)", 15, 240, 60, 15, key="cancel_dur")
                notes = st.text_area("Notas", value="", key="cancel_notes")
                ok = st.form_submit_button("Guardar cancelación")
            if ok:
                parse_hhmm(start_time)
                exec1(
                    engine,
                    """
                    INSERT INTO exceptions(student_id, ex_date, action, start_time, duration_min, lesson_type, horse, notes)
                    VALUES(:sid,:d,'cancel',:st,:dur,'','',:no);
                    """,
                    {"sid": student_id, "d": ex_date, "st": start_time.strip(), "dur": int(duration), "no": notes.strip()},
                )
                st.success("Cancelación guardada.")
                st.rerun()

        with c2:
            st.markdown("**Clase extra (agregar puntual)**")
            with st.form("ex_add"):
                ex_date = st.date_input("Fecha", value=date.today(), key="add_date")
                start_time = st.text_input("Hora inicio (HH:MM)", value="19:00", key="add_time")
                duration = st.number_input("Duración (min)", 15, 240, 60, 15, key="add_dur")
                lesson_type = st.text_input("Tipo (opcional)", value="", key="add_type")
                horse = st.text_input("Caballo (opcional)", value="", key="add_horse")
                notes = st.text_area("Notas", value="", key="add_notes")
                ok = st.form_submit_button("Guardar clase extra")
            if ok:
                parse_hhmm(start_time)
                exec1(
                    engine,
                    """
                    INSERT INTO exceptions(student_id, ex_date, action, start_time, duration_min, lesson_type, horse, notes)
                    VALUES(:sid,:d,'add',:st,:dur,:lt,:h,:no);
                    """,
                    {
                        "sid": student_id,
                        "d": ex_date,
                        "st": start_time.strip(),
                        "dur": int(duration),
                        "lt": lesson_type.strip(),
                        "h": horse.strip(),
                        "no": notes.strip(),
                    },
                )
                st.success("Clase extra guardada.")
                st.rerun()

    with tab2:
        st.caption("Crea 2 excepciones: cancel + add (sin tocar el fijo).")
        with st.form("ex_move"):
            col1, col2 = st.columns(2)
            with col1:
                from_date = st.date_input("Fecha original", value=date.today(), key="move_from_date")
                from_time = st.text_input("Hora original (HH:MM)", value="18:00", key="move_from_time")
                from_dur = st.number_input("Duración (min)", 15, 240, 60, 15, key="move_from_dur")
                cancel_notes = st.text_area("Notas cancelación", value="Reprograma", key="move_cancel_notes")
            with col2:
                to_date = st.date_input("Nueva fecha", value=date.today() + timedelta(days=2), key="move_to_date")
                to_time = st.text_input("Nueva hora (HH:MM)", value="19:00", key="move_to_time")
                to_dur = st.number_input("Duración (min)", 15, 240, 60, 15, key="move_to_dur")
                lesson_type = st.text_input("Tipo (opcional)", value="", key="move_type")
                horse = st.text_input("Caballo (opcional)", value="", key="move_horse")
                add_notes = st.text_area("Notas nueva clase", value="Recupera clase", key="move_add_notes")
            ok = st.form_submit_button("Guardar reprogramación")

        if ok:
            parse_hhmm(from_time)
            parse_hhmm(to_time)
            exec1(
                engine,
                """
                INSERT INTO exceptions(student_id, ex_date, action, start_time, duration_min, lesson_type, horse, notes)
                VALUES(:sid,:d,'cancel',:st,:dur,'','',:no);
                """,
                {"sid": student_id, "d": from_date, "st": from_time.strip(), "dur": int(from_dur), "no": cancel_notes.strip()},
            )
            exec1(
                engine,
                """
                INSERT INTO exceptions(student_id, ex_date, action, start_time, duration_min, lesson_type, horse, notes)
                VALUES(:sid,:d,'add',:st,:dur,:lt,:h,:no);
                """,
                {
                    "sid": student_id,
                    "d": to_date,
                    "st": to_time.strip(),
                    "dur": int(to_dur),
                    "lt": lesson_type.strip(),
                    "h": horse.strip(),
                    "no": add_notes.strip(),
                },
            )
            st.success("Reprogramación guardada.")
            st.rerun()

    with tab3:
        with st.form("absence_add"):
            start_d = st.date_input("Desde", value=date.today(), key="abs_start")
            end_d = st.date_input("Hasta", value=date.today() + timedelta(days=7), key="abs_end")
            reason = st.text_area("Motivo (opcional)", value="Vacaciones", key="abs_reason")
            ok = st.form_submit_button("Guardar ausencia")

        if ok:
            if end_d < start_d:
                st.error("'Hasta' debe ser >= 'Desde'.")
            else:
                exec1(
                    engine,
                    "INSERT INTO absences(student_id, start_date, end_date, reason) VALUES(:sid,:s,:e,:r);",
                    {"sid": student_id, "s": start_d, "e": end_d, "r": reason.strip()},
                )
                st.success("Ausencia guardada.")
                st.rerun()


# ============ SEMANA ESPECÍFICA ============
elif page == "Semana específica":
    st.subheader("Semana específica")
    ref = st.date_input("Elegí un día de la semana", value=date.today())
    ws = week_start(ref)
    we = ws + timedelta(days=6)
    st.caption(f"Semana: {ws.isoformat()} → {we.isoformat()}")

    df, warnings = build_week_schedule(engine, ref)

    if warnings:
        with st.expander(f"⚠️ {len(warnings)} posibles colisiones"):
            for w in warnings:
                st.warning(w)

    if df.empty:
        st.info("No hay clases esa semana.")
    else:
        st.dataframe(df, use_container_width=True, height=520)