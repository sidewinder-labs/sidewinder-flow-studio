import json

import check_reports


def _by_name(results):
    return {r.name: r for r in results}


def test_every_kind_of_problem_is_found(reports_db):
    r = _by_name(check_reports.check_all())
    assert r["sales_ok"].status == "ok", r["sales_ok"]
    assert r["plain_table"].status == "ok"
    assert r["old_explore"].status == "ok"
    assert r["deprecated_width"].status == "warning"
    assert "use_container_width" in r["deprecated_width"].warnings[0]
    assert r["removed_param"].status == "warning"
    assert "use_column_width" in r["removed_param"].warnings[0]
    assert r["removed_function"].status == "failed"
    assert "experimental_rerun" in r["removed_function"].errors[0]
    assert r["broken_code"].status == "failed"
    assert "no_such_column" in r["broken_code"].errors[0]


def test_a_draft_is_checked_against_the_published_data(reports_db):
    fixed = check_reports.check_report("deprecated_width", code="st.dataframe(df, width='stretch')")
    assert fixed.status == "ok", fixed


def test_unknown_report_fails(reports_db):
    assert check_reports.check_all(["nope"])[0].status == "failed"


def test_cli_exit_codes_and_json(reports_db, capsys):
    assert check_reports.main(["--db", str(reports_db), "--report", "sales_ok"]) == 0
    assert check_reports.main(["--db", str(reports_db), "--report", "deprecated_width"]) == 0
    assert check_reports.main(["--db", str(reports_db), "--report", "deprecated_width", "--strict"]) == 1
    assert check_reports.main(["--db", str(reports_db), "--report", "broken_code"]) == 1
    capsys.readouterr()
    check_reports.main(["--db", str(reports_db), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert out["streamlit"] and len(out["results"]) == 7
