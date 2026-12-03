"""Tests for audit artifacts, SHA-256 tamper detection, explainability, and Typer CLI."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from typer.testing import CliRunner

from algo_deca.audit import explain_student_assignment, write_run_artifacts
from algo_deca.cli import app
from algo_deca.io_utils import load_and_validate_inputs
from algo_deca.models import AppConfig
from algo_deca.sample_data import generate_sample_dataset
from algo_deca.solver import solve_assignments

runner = CliRunner()


def test_audit_artifacts_and_tamper_detection(tmp_path: Path) -> None:
    s_path, c_path = generate_sample_dataset(
        tmp_path / "students.csv",
        tmp_path / "classes.csv",
        num_students=30,
        num_classes=6,
        num_choices=5,
        seed=7,
    )
    cfg = AppConfig()
    students, classes, warnings = load_and_validate_inputs(s_path, c_path, cfg)
    res = solve_assignments(students, classes, cfg, warnings=warnings)

    artifacts = write_run_artifacts(
        result=res,
        config=cfg,
        students_path=s_path,
        classes_path=c_path,
        output_dir=tmp_path / "outputs",
    )

    # Valid UUIDv4
    parsed_uuid = uuid.UUID(artifacts.run_id)
    assert parsed_uuid.version == 4
    assert artifacts.assignments_csv.exists()
    assert artifacts.manifest_json.exists()
    assert artifacts.report_md.exists()

    manifest = json.loads(artifacts.manifest_json.read_text(encoding="utf-8"))
    assert manifest["run_id"] == artifacts.run_id
    assert manifest["summary"]["total_students"] == 30

    # Explain works and confirms SHA-256 integrity
    explained = explain_student_assignment(artifacts.run_dir, students[0].student_id)
    assert explained["csv_integrity_ok"] is True

    # Tampering with CSV is detected by explain
    original_text = artifacts.assignments_csv.read_text(encoding="utf-8")
    artifacts.assignments_csv.write_text(original_text + "\n", encoding="utf-8")
    tampered = explain_student_assignment(artifacts.run_dir, students[0].student_id)
    assert tampered["csv_integrity_ok"] is False


def test_cli_end_to_end(tmp_path: Path) -> None:
    s_path = tmp_path / "students.csv"
    c_path = tmp_path / "classes.csv"
    out_dir = tmp_path / "outputs"

    gen_res = runner.invoke(
        app,
        [
            "generate-sample",
            "--students-out",
            str(s_path),
            "--classes-out",
            str(c_path),
            "--num-students",
            "40",
            "--num-classes",
            "6",
        ],
    )
    assert gen_res.exit_code == 0, gen_res.output

    val_res = runner.invoke(
        app,
        ["validate", "--students", str(s_path), "--classes", str(c_path)],
    )
    assert val_res.exit_code == 0, val_res.output
    assert "Validation passed" in val_res.output

    solve_res = runner.invoke(
        app,
        [
            "solve",
            "--students",
            str(s_path),
            "--classes",
            str(c_path),
            "--output-dir",
            str(out_dir),
        ],
    )
    assert solve_res.exit_code == 0, solve_res.output
    assert "Optimal" in solve_res.output

    run_dirs = list(out_dir.glob("run_*"))
    assert len(run_dirs) == 1

    explain_res = runner.invoke(app, ["explain", str(run_dirs[0]), "STU-0001"])
    assert explain_res.exit_code == 0, explain_res.output
    assert "VERIFIED" in explain_res.output


def test_cli_generate_config_creates_classes_and_config(tmp_path: Path) -> None:
    s_path = tmp_path / "My Students-File.csv"
    s_path.write_text(
        "Nom complet,voeu_1,voeu_2\n"
        "Alice,Math,Bio\n"
        "Bob,Math,Phys\n"
        "Charlie,Bio,Phys\n"
        "Dana,Phys,Math\n",
        encoding="utf-8",
    )
    out_folder = tmp_path / "generated"

    gen_res = runner.invoke(
        app,
        [
            "generate-config",
            "-s",
            str(s_path),
            "-o",
            str(out_folder),
            "--max-capacity",
            "5",
            "--min-capacity",
            "0",
        ],
    )
    assert gen_res.exit_code == 0, gen_res.output
    classes_files = list(out_folder.glob("classes_my_students_file_*.csv"))
    config_files = list(out_folder.glob("config_my_students_file_*.toml"))
    assert len(classes_files) == 1
    assert len(config_files) == 1

    cfg_text = config_files[0].read_text(encoding="utf-8")
    assert 'student_id = "Nom complet"' in cfg_text
    assert 'choice_columns = ["voeu_1", "voeu_2"]' in cfg_text

    val_res = runner.invoke(app, ["validate", "-c", str(config_files[0])])
    assert val_res.exit_code == 0, val_res.output


def test_cli_clean_matches_instructors_with_minor_typos(tmp_path: Path) -> None:
    assign_csv = tmp_path / "assignments_20261203_120000_abcd1234.csv"
    assign_csv.write_text(
        "run_id,run_timestamp_utc,student_id,assigned_class,assigned_rank,preference_score\n"
        "id1,2026-12-03T12:00:00Z,Alice,DELLA SUDDA Magali. Pourquoi travailler,1,100\n"
        "id1,2026-12-03T12:00:00Z,Bob,LEMOING Sébastien. Text as data,2,80\n"
        "id1,2026-12-03T12:00:00Z,Charlie,BUYSSENS Jean. Ethnographie,1,100\n",
        encoding="utf-8",
    )
    map_csv = tmp_path / "map.csv"
    map_csv.write_text(
        "class_code,instructor\n"
        "2A_DECA_4_5,DELLA SUDA Magali\n"
        "2A_DECA_4_8,LE MOING Sébastien\n"
        "2A_DECA_4_13,BUYSSENS JEAN\n",
        encoding="utf-8",
    )
    out_csv = tmp_path / "clean.csv"
    res = runner.invoke(
        app,
        ["clean", "-a", str(assign_csv), "-m", str(map_csv), "-o", str(out_csv)],
    )
    assert res.exit_code == 0, res.output
    text = out_csv.read_text(encoding="utf-8")
    assert "Alice,2A_DECA_4_5" in text
    assert "Bob,2A_DECA_4_8" in text
    assert "Charlie,2A_DECA_4_13" in text
