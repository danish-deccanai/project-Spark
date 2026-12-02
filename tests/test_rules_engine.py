from spark_audit.agent.rules_engine import decide


def base(**over):
    cmp = {
        "reference_page": "ok", "competitor_page": "ok", "client_exclusive": False,
        "condition": {"ref": "", "oc": ""},
        "brand": {"ref": "Huggies", "oc": "Huggies", "relation": "same", "oc_role": "brand"},
        "product_type": {"ref": "diapers", "oc": "diapers", "relation": "same", "extra_items": False},
        "model_number": {"ref": "", "oc": "", "relation": "missing_both"},
        "attributes": {
            "size": {"ref": "Stage 3", "oc": "Stage 3", "relation": "same"},
            "count": {"ref": "60", "oc": "60", "relation": "same"},
        },
        "category": None, "images_match": True, "linked_variant": "not_applicable",
    }
    cmp.update(over)
    return cmp


def test_exact_match():
    d = decide(base())
    assert (d.match_type, d.check_id, d.expected_note) == ("exact_match", "C12", "")


def test_c1_page_problems():
    assert decide(base(reference_page="not_found")).match_type == "reference_page_problem"
    d = decide(base(competitor_page="search_results"))
    assert (d.match_type, d.expected_note) == ("competitor_page_problem", "Page Error")


def test_c2_client_exclusive_not_validated():
    d = decide(base(client_exclusive=True))
    assert d.match_type is None and d.check_id == "C2"


def test_c3_refurbished_vs_new():
    d = decide(base(condition={"ref": "new", "oc": "Reacondicionado"}))
    assert (d.match_type, d.check_id, d.expected_note) == ("incorrect_match", "C3", "Condition")


def test_c3_both_refurbished_passes():
    d = decide(base(condition={"ref": "refurbished", "oc": "reacondicionado"}))
    assert d.match_type == "exact_match"


def test_c3_refurbished_reference_and_no_condition_on_oc():
    # A page with no condition counts as new.
    d = decide(base(condition={"ref": "Refurbished", "oc": ""}))
    assert (d.match_type, d.check_id) == ("incorrect_match", "C3")


def test_c3_refurbished_vs_renewed():
    d = decide(base(condition={"ref": "refurbished", "oc": "renovado"}))
    assert d.match_type == "incorrect_match"


def test_c3_open_box_and_used():
    assert decide(base(condition={"ref": "", "oc": "caja abierta"})).match_type == "incorrect_match"
    assert decide(base(condition={"ref": "nuevo", "oc": "seminuevo"})).match_type == "incorrect_match"


def test_c4_manufacturer_vs_seller():
    manu = decide(base(brand={"ref": "HP", "oc": "Generic", "relation": "different", "oc_role": "manufacturer"}))
    assert (manu.match_type, manu.check_id) == ("incorrect_match", "C4")
    seller = decide(base(brand={"ref": "HP", "oc": "HP Store", "relation": "different", "oc_role": "seller"}))
    assert seller.match_type == "exact_match"


def test_c5_extra_items():
    d = decide(base(product_type={"ref": "TV", "oc": "TV with table", "relation": "same", "extra_items": True}))
    assert d.check_id == "C5"


def test_c6_model_special_characters_ignored():
    same = decide(base(model_number={"ref": "KL-N50", "oc": "KLN50", "relation": "different"}))
    assert same.match_type == "exact_match"
    diff = decide(base(model_number={"ref": "SC-1904", "oc": "SC-1902", "relation": "different"}))
    assert (diff.match_type, diff.expected_note) == ("incorrect_match", "Model")


def test_c7_mismatch_wins_over_missing():
    attrs = {"size": {"ref": "M", "oc": "XL", "relation": "different"},
             "colour": {"ref": "Black", "oc": "", "relation": "missing_oc"}}
    d = decide(base(attributes=attrs))
    assert (d.match_type, d.check_id, d.expected_note) == ("incorrect_match", "C7", "Size")


def test_c8_primary_missing_is_not_sure():
    attrs = {"count": {"ref": "60", "oc": "", "relation": "missing_oc"}}
    d = decide(base(attributes=attrs))
    assert (d.match_type, d.check_id) == ("not_sure", "C8")


def test_c8_missing_model_or_material_with_matching_images_ok():
    attrs = {"material": {"ref": "cotton", "oc": "", "relation": "missing_oc"},
             "upc": {"ref": "123", "oc": "", "relation": "missing_oc"}}
    assert decide(base(attributes=attrs, images_match=True)).match_type == "exact_match"
    # Images differ: material now counts as missing, but one non-primary missing attribute is still not enough.
    assert decide(base(attributes=attrs, images_match=False)).match_type == "exact_match"
    attrs["style"] = {"ref": "striped", "oc": "", "relation": "missing_oc"}
    assert decide(base(attributes=attrs, images_match=False)).match_type == "not_sure"


def test_c8_missing_colour_with_matching_image_is_ambiguous():
    attrs = {"colour": {"ref": "Blue", "oc": "", "relation": "missing_oc"}}
    d = decide(base(attributes=attrs, images_match=True))
    assert d.match_type == "not_sure" and d.ambiguous


def test_c9_category_mandatory_missing():
    attrs = {"load_index": {"ref": "91", "oc": "", "relation": "missing_oc"}}
    d = decide(base(attributes=attrs, category="tyres"))
    assert (d.match_type, d.check_id) == ("not_sure", "C9")


def test_c10_linked_variant():
    assert decide(base(linked_variant="different")).match_type == "incorrect_match"
    assert decide(base(linked_variant="unclear")).match_type == "not_sure"


def test_c11_equivalent_counts_as_match():
    attrs = {"colour": {"ref": "Black", "oc": "Jet Black", "relation": "equivalent", "exception": "colour family"}}
    d = decide(base(attributes=attrs))
    assert d.match_type == "exact_match" and d.exceptions_applied


# ---------------------------------------------------------------------------------------------------
# Regression cases from the human-vs-agent delta (evaluation report, 2 Dec). Each mirrors what the vision
# model read on the real task; the expected answer is the human auditor's.

def test_delta_3uzcnr_packaging_label_and_barcode():
    # "Container" vs "JAR" is a store label; both show the same 1 kg carton and the barcodes match.
    attrs = {"size": {"ref": "1 kg", "oc": "1 Lt", "relation": "equivalent", "exception": "image shows 1 kg"},
             "container_type": {"ref": "Container", "oc": "JAR", "relation": "different"}}
    cmp = base(attributes=attrs, urls={"ref": "https://www.walmart.com.mx/ip/00750223225172",
                                       "oc": "https://www.lacomer.com.mx/lacomer/#!/detarticulo/7502232251722/0/1185/1///"})
    d = decide(cmp)
    assert d.match_type == "exact_match" and any(e.startswith("barcode") for e in d.evidence)
    # Without the barcode the matching images are enough to ignore the label.
    assert decide(base(attributes=attrs)).match_type == "exact_match"


def test_delta_3azqbq_count_one_not_stated_on_oc():
    attrs = {"size": {"ref": "400ml", "oc": "400 ml", "relation": "same"},
             "count": {"ref": "1", "oc": "", "relation": "missing_oc"},
             "skin_type": {"ref": "All", "oc": "", "relation": "missing_oc"}}
    # Single unit on WM and no multi-pack on OC: count is not really missing.
    assert decide(base(attributes=attrs)).match_type == "exact_match"
    # Barcode in the WM URL matches the EAN in the OC URL (check digit dropped on WM).
    d = decide(base(attributes=attrs, images_match=False,
                    urls={"ref": "https://www.walmart.com.mx/ip/00750630625440",
                          "oc": "https://www.lacomer.com.mx/lacomer/#!/detarticulo/7506306254404/0/922/1///"}))
    assert d.match_type == "exact_match"


def test_delta_80b70x_multipack_in_competitor_url():
    attrs = {"colour": {"ref": "214 raspberry for life", "oc": "Raspberry Life", "relation": "same"}}
    d = decide(base(attributes=attrs, urls={"ref": "https://www.walmart.com.mx/ip/00360052318889",
                                            "oc": "https://www.heb.com.mx/loreal-labial-infallible-x3-2-gr-671331/p"}))
    assert (d.match_type, d.check_id, d.expected_note) == ("incorrect_match", "C7", "Pack")
    # The same from the titles or the model's unit count.
    assert decide(base(title={"ref": "Labial L'Oreal", "oc": "Labial L'Oreal X3"})).match_type == "incorrect_match"
    assert decide(base(units={"ref": "1", "oc": "3"})).match_type == "incorrect_match"


def test_multipack_patterns_do_not_misfire():
    from spark_audit.agent.identity import units_stated

    assert units_stated("Toallitas 80 count", "Salchicha 20 piezas 1 kg", "Cable 4x4", "TV 55 pulgadas 4K") is None
    assert units_stated("Pack of 3 lipsticks") == 3 and units_stated("paquete de 2 jabones") == 2
    assert units_stated("/loreal-labial-infallible-x3-2-gr-671331/p") == 3
    assert units_stated("Shampoo 2-pack") == 2


def test_delta_descriptive_missing_with_matching_images():
    # 6LARXH: gender and age group of a phone bag are descriptive; colour is inferred from the image.
    attrs = {"colour": {"ref": "", "oc": "Blue", "relation": "missing_ref", "kind": "defining",
                        "inferred": "blue, visible in the WM image"},
             "gender": {"ref": "", "oc": "Genderless", "relation": "missing_ref", "kind": "descriptive"},
             "age_group": {"ref": "", "oc": "Adults", "relation": "missing_ref", "kind": "descriptive"}}
    d = decide(base(attributes=attrs, category="handbags"))
    assert d.match_type == "exact_match" and d.resolved_missing == 3
    # 8VBEFV / 5QR730: a value only one page lists, same pack in the images.
    for name, val in (("format", "Blocks"), ("flavour", "Natural")):
        a = {name: {"ref": val, "oc": "", "relation": "missing_oc", "kind": "descriptive"}}
        assert decide(base(attributes=a)).match_type == "exact_match"


def test_defining_missing_still_not_sure():
    # A real gap stays Not Sure: size not shown and not inferable, images do not settle it.
    attrs = {"size": {"ref": "500 ml", "oc": "", "relation": "missing_oc", "kind": "defining", "inferred": ""}}
    assert decide(base(attributes=attrs, images_match=False)).match_type == "not_sure"


def test_real_difference_still_incorrect():
    # 416XYO: 190 ml vs 200 ml stays Incorrect Match.
    attrs = {"size": {"ref": "190ml", "oc": "200 Ml", "relation": "different", "kind": "defining"}}
    d = decide(base(attributes=attrs, images_match=False))
    assert (d.match_type, d.expected_note) == ("incorrect_match", "Size")


def test_barcode_matching_rules():
    from spark_audit.agent.identity import codes_in_url, same_code

    assert codes_in_url("https://www.walmart.com.mx/ip/00750304837715")[0] == "750304837715"
    assert same_code("750304837715", "7503048377156")       # check digit dropped
    assert not same_code("750304837715", "7503048377199")
    assert not same_code("420978", "420978")                 # short store IDs never count
