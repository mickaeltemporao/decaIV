"""Configuration loading, tabular file reading (CSV/XLSX), and input validation."""

from __future__ import annotations

import csv
import hashlib
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import openpyxl
from pydantic import ValidationError

from algo_deca.models import AppConfig, ClassInfo, DataValidationError, StudentPreference


def sha256_file(path: Path) -> str:
    """Compute the SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def load_config(config_path: Path) -> AppConfig:
    """Load and validate TOML configuration, resolving relative paths against config_path."""
    if not config_path.exists():
        raise DataValidationError([f"Config file not found: {config_path}"])
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        config = AppConfig.model_validate(raw)
    except (tomllib.TOMLDecodeError, ValidationError, ValueError) as exc:
        raise DataValidationError([f"Invalid configuration in {config_path}: {exc}"]) from exc

    base_dir = config_path.resolve().parent
    for field_name in ("students_file", "classes_file", "output_dir"):
        raw_path = Path(getattr(config.paths, field_name))
        if not raw_path.is_absolute():
            setattr(config.paths, field_name, str((base_dir / raw_path).resolve()))
    return config


def _format_cell(value: object) -> str:
    """Convert a CSV or Excel cell value to a clean, stripped string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value).strip()
    return str(value).strip()


def _read_tabular(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a .csv or .xlsx file into (headers, list of row dicts)."""
    if not path.exists():
        raise DataValidationError([f"Input file not found: {path}"])

    suffix = path.suffix.lower()
    if suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                raise DataValidationError([f"CSV file is empty or missing headers: {path}"])
            headers = [h.strip() for h in reader.fieldnames]
            rows: list[dict[str, str]] = []
            for raw_row in reader:
                cleaned = {
                    (k.strip() if k is not None else ""): _format_cell(v)
                    for k, v in raw_row.items()
                }
                if any(val != "" for val in cleaned.values()):
                    rows.append(cleaned)
            return headers, rows

    if suffix == ".xlsx":
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb.active
            if ws is None:
                raise DataValidationError([f"Excel workbook has no active sheet: {path}"])
            row_iter = ws.iter_rows(values_only=True)
            try:
                raw_headers = next(row_iter)
            except StopIteration as exc:
                raise DataValidationError([f"Excel file is empty: {path}"]) from exc
            headers = [_format_cell(h) for h in raw_headers]
            if not any(headers):
                raise DataValidationError([f"Excel header row is empty: {path}"])
            rows = []
            for raw_row in row_iter:
                row_dict = {
                    headers[idx]: _format_cell(raw_row[idx] if idx < len(raw_row) else None)
                    for idx in range(len(headers))
                    if headers[idx] != ""
                }
                if any(val != "" for val in row_dict.values()):
                    rows.append(row_dict)
            return [h for h in headers if h != ""], rows
        finally:
            wb.close()

    raise DataValidationError(
        [f"Unsupported file format '{path.suffix}' for {path}. Use .csv or .xlsx."]
    )


def _parse_flag(value: str, field_name: str, row_num: int, errors: list[str]) -> bool:
    """Parse a 0/1 or boolean flag string, recording an error if invalid."""
    norm = value.strip().lower()
    if norm in ("", "0", "false", "non", "no"):
        return False
    if norm in ("1", "true", "oui", "yes"):
        return True
    errors.append(
        f"Students row {row_num}: '{field_name}' must be 0 or 1, got '{value}'."
    )
    return False


def _parse_int(value: str, field_name: str, row_num: int, errors: list[str]) -> int | None:
    """Parse a non-negative integer string, recording an error if invalid."""
    if value == "":
        errors.append(f"Classes row {row_num}: '{field_name}' is empty.")
        return None
    try:
        parsed = int(value)
    except ValueError:
        errors.append(f"Classes row {row_num}: '{field_name}' must be an integer, got '{value}'.")
        return None
    if parsed < 0:
        errors.append(f"Classes row {row_num}: '{field_name}' must be >= 0, got {parsed}.")
        return None
    return parsed


def load_and_validate_inputs(
    students_path: Path,
    classes_path: Path,
    config: AppConfig,
) -> tuple[list[StudentPreference], list[ClassInfo], list[str]]:
    """Load, cross-validate, and return (students, classes, warnings)."""
    errors: list[str] = []
    warnings: list[str] = []

    class_headers, class_rows = _read_tabular(classes_path)
    student_headers, student_rows = _read_tabular(students_path)

    cols = config.columns
    opt = config.optimization
    required_class_cols = [cols.class_id]
    if opt.default_max_capacity is None:
        required_class_cols.append(cols.max_capacity)
    missing_class_cols = [c for c in required_class_cols if c not in class_headers]
    if missing_class_cols:
        errors.append(
            f"Classes file missing required column(s): {', '.join(missing_class_cols)}"
        )

    has_max_capacity = cols.max_capacity in class_headers
    has_min_capacity = cols.min_capacity in class_headers
    has_time_slot = cols.time_slot in class_headers
    has_eligible_classes = cols.eligible_classes in student_headers
    has_unavailable_slots = cols.unavailable_slots in student_headers
    has_priority = cols.priority in student_headers
    has_invalid = cols.invalid in student_headers

    required_student_cols = [cols.student_id, *cols.choice_columns]
    missing_student_cols = [c for c in required_student_cols if c not in student_headers]
    if missing_student_cols:
        errors.append(
            f"Students file missing required column(s): {', '.join(missing_student_cols)}"
        )

    if errors:
        raise DataValidationError(errors)

    classes: list[ClassInfo] = []
    seen_class_ids: set[str] = set()
    class_time_slots: dict[str, str] = {}
    for idx, row in enumerate(class_rows, start=2):
        cid = row.get(cols.class_id, "")
        if not cid:
            errors.append(f"Classes row {idx}: '{cols.class_id}' is empty.")
            continue
        if cid in seen_class_ids:
            errors.append(f"Classes row {idx}: duplicate class_id '{cid}'.")
            continue
        seen_class_ids.add(cid)

        raw_max = row.get(cols.max_capacity, "") if has_max_capacity else ""
        if raw_max != "":
            max_cap = _parse_int(raw_max, cols.max_capacity, idx, errors)
        elif opt.default_max_capacity is not None:
            max_cap = opt.default_max_capacity
        else:
            errors.append(f"Classes row {idx}: '{cols.max_capacity}' is empty.")
            max_cap = None

        raw_min = row.get(cols.min_capacity, "") if has_min_capacity else ""
        if raw_min != "":
            min_cap = _parse_int(raw_min, cols.min_capacity, idx, errors)
        else:
            min_cap = opt.default_min_capacity

        if max_cap is None or min_cap is None:
            continue
        if min_cap > max_cap:
            errors.append(
                f"Classes row {idx} ('{cid}'): min_capacity ({min_cap}) > max_capacity ({max_cap})."
            )
            continue

        t_slot = row.get(cols.time_slot, "") if has_time_slot else ""
        if t_slot:
            class_time_slots[cid] = t_slot
        classes.append(
            ClassInfo(
                class_id=cid,
                max_capacity=max_cap,
                min_capacity=min_cap,
                time_slot=t_slot or None,
            )
        )

    if not classes and not errors:
        errors.append("Classes file contains no class records.")

    students: list[StudentPreference] = []
    seen_student_ids: set[str] = set()
    mentioned_classes: set[str] = set()
    mention_counts: dict[str, int] = {c.class_id: 0 for c in classes}
    partial_rank_count = 0
    no_choice_count = 0

    for idx, row in enumerate(student_rows, start=2):
        sid = row.get(cols.student_id, "")
        if not sid:
            errors.append(f"Students row {idx}: '{cols.student_id}' is empty.")
            continue
        if sid in seen_student_ids:
            errors.append(f"Students row {idx}: duplicate student_id '{sid}'.")
            continue
        seen_student_ids.add(sid)

        eligible_set: set[str] | None = None
        if has_eligible_classes:
            raw_elig = row.get(cols.eligible_classes, "")
            if raw_elig != "":
                elig_items = [item.strip() for item in raw_elig.split(";") if item.strip()]
                unknown_elig = [item for item in elig_items if item not in seen_class_ids]
                if unknown_elig:
                    errors.append(
                        f"Students row {idx} ('{sid}'): unknown class(es) in "
                        f"'{cols.eligible_classes}': {', '.join(unknown_elig)}."
                    )
                else:
                    eligible_set = set(elig_items)

        if has_unavailable_slots:
            raw_unavail = row.get(cols.unavailable_slots, "")
            if raw_unavail != "":
                unavail_slots = {item.strip() for item in raw_unavail.split(";") if item.strip()}
                if unavail_slots and class_time_slots:
                    base_pool = eligible_set if eligible_set is not None else set(seen_class_ids)
                    eligible_set = {
                        cid
                        for cid in base_pool
                        if class_time_slots.get(cid) not in unavail_slots
                    }

        choices: list[str] = []
        seen_choices: set[str] = set()
        for col_name in cols.choice_columns:
            choice = row.get(col_name, "")
            if choice == "":
                continue
            if choice in seen_choices:
                errors.append(
                    f"Students row {idx} ('{sid}'): duplicate class '{choice}' in preferences."
                )
                continue
            if seen_class_ids and choice not in seen_class_ids:
                errors.append(
                    f"Students row {idx} ('{sid}'): unknown class '{choice}' in '{col_name}'."
                )
                continue
            if eligible_set is not None and choice not in eligible_set:
                errors.append(
                    f"Students row {idx} ('{sid}'): ranked class '{choice}' in '{col_name}' "
                    "conflicts with student's schedule eligibility."
                )
                continue
            seen_choices.add(choice)
            choices.append(choice)
            mentioned_classes.add(choice)
            if choice in mention_counts:
                mention_counts[choice] += 1

        if not choices:
            no_choice_count += 1
        elif len(choices) < len(cols.choice_columns):
            partial_rank_count += 1

        is_priority = (
            _parse_flag(row.get(cols.priority, ""), cols.priority, idx, errors)
            if has_priority
            else False
        )
        is_invalid = (
            _parse_flag(row.get(cols.invalid, ""), cols.invalid, idx, errors)
            if has_invalid
            else False
        )
        if is_priority and is_invalid:
            errors.append(
                f"Students row {idx} ('{sid}'): student cannot have both "
                f"'{cols.priority}=1' and '{cols.invalid}=1'."
            )
            continue

        if not choices:
            is_invalid = True

        students.append(
            StudentPreference(
                student_id=sid,
                choices=choices,
                eligible_classes=sorted(eligible_set) if eligible_set is not None else None,
                priority=is_priority,
                invalid=is_invalid,
            )
        )

    if not students and not errors:
        errors.append("Students file contains no student records.")

    if classes and students:
        total_max = sum(c.max_capacity for c in classes)
        total_min = sum(c.min_capacity for c in classes)
        if total_max < len(students):
            errors.append(
                f"Insufficient total class capacity: {total_max} seats for "
                f"{len(students)} students."
            )
        if total_min > len(students):
            errors.append(
                f"Infeasible minimum capacities: sum(min_capacity)={total_min} > "
                f"{len(students)} students."
            )

    if errors:
        raise DataValidationError(errors)

    if no_choice_count > 0:
        warnings.append(
            f"{no_choice_count} student(s) had no ranked choices and were marked "
            "invalid (placed last)."
        )

    if partial_rank_count > 0:
        warnings.append(
            f"{partial_rank_count} student(s) ranked fewer than "
            f"{len(cols.choice_columns)} choices."
        )

    unmentioned = sorted(seen_class_ids - mentioned_classes)
    if unmentioned:
        warnings.append(
            f"{len(unmentioned)} class(es) received zero preference mentions: "
            f"{', '.join(unmentioned[:5])}"
            + ("..." if len(unmentioned) > 5 else "")
        )

    under_min_mentions = [
        f"{c.class_id} ({mention_counts.get(c.class_id, 0)} mentions < min {c.min_capacity})"
        for c in classes
        if c.min_capacity > 0 and mention_counts.get(c.class_id, 0) < c.min_capacity
    ]
    if under_min_mentions:
        warnings.append(
            "Some classes have fewer preference mentions than min_capacity; unranked eligible "
            "students may be needed to satisfy minimums (or allow_unranked=false will be "
            f"infeasible): {', '.join(under_min_mentions[:5])}"
            + ("..." if len(under_min_mentions) > 5 else "")
        )

    weights = config.optimization.rank_weights
    if len(weights) >= 2 and config.optimization.tie_break_epsilon > 0:
        min_gap = min(
            weights[i] - weights[i + 1]
            for i in range(len(weights) - 1)
            if weights[i] > weights[i + 1]
        )
        max_tie_sum = len(students) * config.optimization.tie_break_epsilon
        if min_gap > 0 and max_tie_sum >= 0.1 * min_gap:
            warnings.append(
                f"tie_break_epsilon ({config.optimization.tie_break_epsilon}) * {len(students)} "
                f"students = {max_tie_sum:.4f}, which is >= 10% of smallest rank weight gap "
                f"({min_gap}). Consider reducing tie_break_epsilon."
            )

    return students, classes, warnings


def generate_classes_from_students(
    students_path: Path,
    classes_out: Path,
    config: AppConfig,
    max_capacity: int | None = None,
    min_capacity: int | None = None,
) -> tuple[Path, int]:
    """Extract unique class IDs from a students file and write a classes CSV/XLSX template."""
    student_headers, student_rows = _read_tabular(students_path)
    cols = config.columns
    configured_choice_cols = [c for c in cols.choice_columns if c in student_headers]
    if configured_choice_cols:
        present_choice_cols = configured_choice_cols
    else:
        excluded_cols = {
            cols.student_id,
            cols.priority,
            cols.invalid,
            cols.eligible_classes,
            cols.unavailable_slots,
        }
        yes_no_tokens = {"oui", "non", "yes", "no", "true", "false", "0", "1"}
        detected_choice_cols: list[str] = []
        for header in student_headers:
            if header in excluded_cols or "groupe" in header.lower():
                continue
            values = [
                v for row in student_rows if (v := row.get(header, "").strip())
            ]
            if not values:
                continue
            unique_vals = set(values)
            # Exclude constant / yes-no columns and high-cardinality (e.g. timestamp) columns.
            if len(unique_vals) <= 2 or all(v.lower() in yes_no_tokens for v in unique_vals):
                continue
            if len(values) > 10 and len(unique_vals) / len(values) > 0.5:
                continue
            if len(values) > len(unique_vals):
                detected_choice_cols.append(header)
        present_choice_cols = detected_choice_cols

    if not present_choice_cols:
        raise DataValidationError(
            [
                "Could not detect any choice columns (none of "
                f"{', '.join(cols.choice_columns)} found, and no multi-choice columns detected)."
            ]
        )

    unique_classes: set[str] = set()
    for row in student_rows:
        for col in present_choice_cols:
            val = row.get(col, "").strip()
            if val and not val.lower().startswith("groupe de conf"):
                unique_classes.add(val)

    if not unique_classes:
        raise DataValidationError(["No class choices found in the students file."])

    resolved_max = (
        max_capacity
        if max_capacity is not None
        else (
            config.optimization.default_max_capacity
            if config.optimization.default_max_capacity is not None
            else 21
        )
    )
    resolved_min = (
        min_capacity if min_capacity is not None else config.optimization.default_min_capacity
    )
    if resolved_max < 0 or resolved_min < 0 or resolved_min > resolved_max:
        raise DataValidationError(
            [f"Invalid capacities: min_capacity={resolved_min}, max_capacity={resolved_max}."]
        )

    sorted_classes = sorted(unique_classes)
    headers = [cols.class_id, cols.max_capacity, cols.min_capacity]
    rows = [[cid, resolved_max, resolved_min] for cid in sorted_classes]

    classes_out.parent.mkdir(parents=True, exist_ok=True)
    suffix = classes_out.suffix.lower()
    if suffix == ".csv":
        with classes_out.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            writer.writerows(rows)
    elif suffix == ".xlsx":
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "classes"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        wb.save(classes_out)
    else:
        raise DataValidationError(
            [f"Unsupported output format '{classes_out.suffix}'. Use .csv or .xlsx."]
        )

    return classes_out, len(sorted_classes)


def _detect_student_id_column(
    headers: list[str], choice_cols: set[str], excluded: set[str]
) -> str:
    """Heuristically pick the student ID column from headers."""
    preferred = ("student_id", "nom complet", "nom", "etudiant", "étudiant", "id")
    lower_map = {h.lower().strip(): h for h in headers}
    for cand in preferred:
        if cand in lower_map and lower_map[cand] not in choice_cols:
            return lower_map[cand]
    for h in headers:
        if h not in choice_cols and h not in excluded and "soumis" not in h.lower():
            return h
    return headers[0]


def _convex_weights_for_count(n: int) -> list[float]:
    """Return convex preference weights of length n."""
    if n == 5:
        return [100.0, 80.0, 55.0, 25.0, 5.0]
    if n == 1:
        return [100.0]
    # Smooth convex curve from 100 down to 5
    return [round(100.0 - 95.0 * ((i / (n - 1)) ** 1.4), 1) for i in range(n)]


def _slugify(name: str) -> str:
    """Convert a filename stem into a lowercase underscore slug."""
    slug = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")
    return slug or "dataset"


def generate_config_and_classes(
    students_path: Path,
    output_dir: Path,
    base_config: AppConfig,
    max_capacity: int | None = None,
    min_capacity: int | None = None,
) -> tuple[Path, Path, int, list[str]]:
    """Auto-detect columns from a students file and write timestamped classes + config files."""
    slug = _slugify(students_path.stem)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    classes_out = output_dir / f"classes_{slug}_{stamp}.csv"
    config_out = output_dir / f"config_{slug}_{stamp}.toml"
    student_headers, student_rows = _read_tabular(students_path)
    cols = base_config.columns
    excluded_cols = {
        cols.priority,
        cols.invalid,
        cols.eligible_classes,
        cols.unavailable_slots,
    }
    yes_no_tokens = {"oui", "non", "yes", "no", "true", "false", "0", "1"}

    detected_choice_cols: list[str] = []
    for header in student_headers:
        if header in excluded_cols or "groupe" in header.lower():
            continue
        values = [v for row in student_rows if (v := row.get(header, "").strip())]
        if not values:
            continue
        unique_vals = set(values)
        if len(unique_vals) <= 2 or all(v.lower() in yes_no_tokens for v in unique_vals):
            continue
        if len(values) > 10 and len(unique_vals) / len(values) > 0.5:
            continue
        if len(values) > len(unique_vals):
            detected_choice_cols.append(header)

    if not detected_choice_cols:
        detected_choice_cols = [c for c in cols.choice_columns if c in student_headers]
    if not detected_choice_cols:
        raise DataValidationError(
            ["Could not detect any choice columns in the students file."]
        )

    student_id_col = _detect_student_id_column(
        student_headers, set(detected_choice_cols), excluded_cols
    )

    unique_classes: set[str] = set()
    for row in student_rows:
        for col in detected_choice_cols:
            val = row.get(col, "").strip()
            if val and not val.lower().startswith("groupe de conf"):
                unique_classes.add(val)

    if not unique_classes:
        raise DataValidationError(["No class choices found in the students file."])

    resolved_max = (
        max_capacity
        if max_capacity is not None
        else (
            base_config.optimization.default_max_capacity
            if base_config.optimization.default_max_capacity is not None
            else 22
        )
    )
    resolved_min = (
        min_capacity
        if min_capacity is not None
        else base_config.optimization.default_min_capacity
    )
    if resolved_max < 0 or resolved_min < 0 or resolved_min > resolved_max:
        raise DataValidationError(
            [f"Invalid capacities: min_capacity={resolved_min}, max_capacity={resolved_max}."]
        )

    sorted_classes = sorted(unique_classes)
    classes_out.parent.mkdir(parents=True, exist_ok=True)
    with classes_out.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([cols.class_id, cols.max_capacity, cols.min_capacity])
        writer.writerows([[cid, resolved_max, resolved_min] for cid in sorted_classes])

    weights = _convex_weights_for_count(len(detected_choice_cols))
    choices_toml = ", ".join(f'"{c}"' for c in detected_choice_cols)
    weights_toml = ", ".join(str(w) for w in weights)

    config_out.parent.mkdir(parents=True, exist_ok=True)
    toml_text = (
        "# Auto-generated algo-deca configuration\n\n"
        "[paths]\n"
        f'students_file = "{students_path.resolve()}"\n'
        f'classes_file = "{classes_out.resolve()}"\n'
        'output_dir = "outputs"\n\n'
        "[columns]\n"
        f'student_id = "{student_id_col}"\n'
        f"choice_columns = [{choices_toml}]\n"
        f'eligible_classes = "{cols.eligible_classes}"\n'
        f'unavailable_slots = "{cols.unavailable_slots}"\n'
        f'priority = "{cols.priority}"\n'
        f'invalid = "{cols.invalid}"\n'
        f'class_id = "{cols.class_id}"\n'
        f'max_capacity = "{cols.max_capacity}"\n'
        f'min_capacity = "{cols.min_capacity}"\n'
        f'time_slot = "{cols.time_slot}"\n\n'
        "[optimization]\n"
        f"rank_weights = [{weights_toml}]\n"
        f"default_max_capacity = {resolved_max}\n"
        f"default_min_capacity = {resolved_min}\n"
        f"priority_weight = {base_config.optimization.priority_weight}\n"
        f"invalid_weight = {base_config.optimization.invalid_weight}\n"
        f"prioritize_partial_rankings = "
        f"{'true' if base_config.optimization.prioritize_partial_rankings else 'false'}\n"
        f"allow_unranked = {'true' if base_config.optimization.allow_unranked else 'false'}\n"
        f"unranked_penalty = {base_config.optimization.unranked_penalty}\n"
        f"tie_break_seed = {base_config.optimization.tie_break_seed}\n"
        f"tie_break_epsilon = {base_config.optimization.tie_break_epsilon}\n"
        f'solver = "{base_config.optimization.solver}"\n'
    )
    config_out.write_text(toml_text, encoding="utf-8")
    return classes_out, config_out, len(sorted_classes), detected_choice_cols
