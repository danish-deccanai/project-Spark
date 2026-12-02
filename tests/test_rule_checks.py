from spark_audit.checks.rule_checks import check_stage
from spark_audit.compare import stage_outcomes


def ids(issues):
    return sorted((i.check_id, i.severity) for i in issues)


def test_exact_match_clean():
    assert check_stage("ann", "exact_match", "Product and its attributes are matching.", "") == []
    assert check_stage("ann", "exact_match", "Product and its attributes are matching", "N/A") == []


def test_exact_match_free_text_note_is_major():
    assert ("R3", "Major") in ids(check_stage("ann", "exact_match", "Product and its attributes are matching",
                                              "Same brand, same specs."))


def test_any_correct_comment_wording_is_accepted():
    # 24/11 calibration: wording is free as long as it is correct.
    assert check_stage("qc", "exact_match", "Both the products and attributes are matching", "") == []
    assert check_stage("qc", "not_sure", "The OC page does not show the size", "Size") == []


def test_incorrect_match_needs_wm_oc_and_keyword():
    good = check_stage("sqc", "incorrect_match",
                       "Product attributes are different (WM: Size is M, OC: Size is XL)", "Size")
    assert good == []
    bad = ids(check_stage("sqc", "incorrect_match", "The competitor does not display the brand.", ""))
    assert ("R1", "Major") in bad and ("R5", "Minor") in bad


def test_note_keyword_rules():
    assert ("R4", "Major") in ids(check_stage("ann", "not_sure", "Info not sufficient on competitor page", "title"))
    assert ids(check_stage("ann", "not_sure", "Info not sufficient on competitor page", "size")) == [("R4", "Minor")]
    assert ids(check_stage("ann", "not_sure", "Info not sufficient on competitor page", "Brand.")) == [("R4", "Minor")]
    assert check_stage("ann", "incorrect_match", "Product attributes are different. WM: Color is Red, OC: Color is Blue",
                       "Color|Size") == []


def test_page_problem_note():
    # 18/11 instruction: Note "Page Error"; old V3 Notes get a Minor reminder; anything else is Major.
    assert check_stage("ann", "competitor_page_problem", "Competitor page shows the home page", "Page Error") == []
    assert check_stage("ann", "competitor_page_problem", "OC 404 not found", "page error") == []
    assert ids(check_stage("ann", "competitor_page_problem", "Competitor error", "Comp error")) == [("R2", "Minor")]
    assert ids(check_stage("ann", "reference_page_problem", "Reference 404", "Size")) == [("R2", "Major")]


def test_stage_outcomes():
    assert stage_outcomes("exact_match", {"ann": "incorrect_match", "qc": "exact_match", "sqc": "exact_match"}) == {
        "ann": "error_made", "qc": "error_corrected", "sqc": "correct"}
    assert stage_outcomes("exact_match", {"ann": "exact_match", "qc": "exact_match", "sqc": "incorrect_match"}) == {
        "ann": "correct", "qc": "correct", "sqc": "error_introduced"}
    assert stage_outcomes("not_sure", {"ann": "exact_match", "qc": "exact_match", "sqc": "exact_match"}) == {
        "ann": "error_made", "qc": "error_missed", "sqc": "error_missed"}
    assert stage_outcomes(None, {"ann": "exact_match"})["ann"] == "pending"
