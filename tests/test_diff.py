"""Diff engine tests. Pure functions: no servers, no files."""

from __future__ import annotations

import pytest

from api_shadow.diff import (
    ERROR,
    MISSING,
    WARN,
    WILDCARD,
    DiffOptions,
    Mask,
    PathError,
    diff_body,
    diff_cookies,
    diff_headers,
    diff_json,
    diff_responses,
    diff_status,
    generalize,
    has_errors,
    normalize_mask_path,
    parse_path,
    parse_set_cookie,
    render_path,
)


def kinds(findings):
    return [(f.path, f.kind, f.severity) for f in findings]


def resp(status=200, data=None, headers=None, encoding="json"):
    body = {"encoding": encoding, "data": data} if data is not None else {"encoding": "empty", "data": None}
    return {"status": status, "headers": headers or {"content-type": "application/json"}, "body": body}


# =========================================================================== paths


def test_render_path_identifiers_and_indices():
    assert render_path(["items", 0, "price"]) == "$.items[0].price"


def test_render_path_quotes_odd_keys():
    assert render_path(["a b", "x.y", "ü"]) == '$["a b"]["x.y"]["ü"]'


def test_render_root():
    assert render_path([]) == "$"


def test_parse_path_roundtrip():
    for p in ["$", "$.a", "$.a[0].b", '$["a b"][3]', "$.items[*].id", '$["quo\\"te"]']:
        assert render_path(parse_path(p)) == p


def test_parse_path_key_wildcard():
    assert parse_path("$.*.id") == [WILDCARD, "id"]
    assert parse_path('$["*"]') == ["*"]  # a literal "*" key is not the wildcard


@pytest.mark.parametrize("bad", ["a.b", "$.", "$[x]", "$[0", '$["open'])
def test_parse_path_rejects_garbage(bad):
    with pytest.raises(PathError):
        parse_path(bad)


def test_generalize_indices():
    assert generalize("$.items[3].tags[12]") == "$.items[*].tags[*]"
    assert generalize("header:date") == "header:date"


def test_normalize_mask_path():
    assert normalize_mask_path("Header:X-Request-ID") == "header:x-request-id"
    assert normalize_mask_path("$.items[2].updated_at") == "$.items[*].updated_at"
    with pytest.raises(PathError):
        normalize_mask_path("status")


# =========================================================================== status


def test_status_equal():
    assert diff_status(200, 200) == []


def test_status_changed_is_error():
    (f,) = diff_status(201, 422)
    assert (f.path, f.kind, f.severity) == ("status", "status_changed", ERROR)
    assert "validation" in f.hint


# =========================================================================== json basics


def test_identical_json_has_no_findings():
    doc = {"a": [1, 2, {"b": None}], "c": "x", "d": True}
    assert diff_json(doc, doc) == []


def test_object_key_order_ignored():
    assert diff_json({"a": 1, "b": 2}, {"b": 2, "a": 1}) == []


def test_value_changed_error():
    assert kinds(diff_json({"a": "x"}, {"a": "y"})) == [("$.a", "value_changed", ERROR)]


def test_nested_paths():
    e = {"items": [{"price": 1}, {"price": 2}]}
    a = {"items": [{"price": 1}, {"price": 3}]}
    assert kinds(diff_json(e, a)) == [("$.items[1].price", "value_changed", ERROR)]


def test_missing_key_error_and_extra_key_warn():
    e = {"a": 1, "b": 2}
    a = {"a": 1, "c": 3}
    assert kinds(diff_json(e, a)) == [("$.b", "missing_key", ERROR), ("$.c", "extra_key", WARN)]


def test_rename_hint_on_missing_and_extra_key_with_same_value():
    findings = diff_json({"user": {"fullName": "Ada Lovelace"}}, {"user": {"full_name": "Ada Lovelace"}})
    assert kinds(findings) == [
        ("$.user.fullName", "missing_key", ERROR),
        ("$.user.full_name", "extra_key", WARN),
    ]
    for f in findings:
        assert "probably renamed `fullName` -> `full_name`" in f.hint


def test_no_rename_hint_when_value_match_is_ambiguous():
    findings = diff_json({"a": 1, "b": 1}, {"c": 1})
    assert all(f.hint is None for f in findings)
    findings = diff_json({"a": 1}, {"b": 1, "c": 1})
    assert all(f.hint is None for f in findings)


def test_no_rename_hint_for_null_values():
    findings = diff_json({"a": None}, {"b": None})
    assert all("renamed" not in (f.hint or "") for f in findings)


def test_extra_key_alone_is_not_a_failure():
    findings = diff_json({"a": 1}, {"a": 1, "new": 2})
    assert not has_errors(findings)


def test_root_type_change():
    assert kinds(diff_json([1], {"a": 1})) == [("$", "type_changed", ERROR)]


def test_bool_is_not_a_number():
    (f,) = diff_json({"a": True}, {"a": 1})
    assert f.kind == "type_changed"


def test_array_length_changed():
    (f,) = diff_json({"a": [1, 2, 3]}, {"a": [1, 2]})
    assert (f.path, f.kind, f.expected, f.actual) == ("$.a", "array_length_changed", 3, 2)
    assert "missing item: 3" in f.hint


def test_arrays_compared_by_index_by_default():
    findings = diff_json([1, 2], [2, 1])
    assert [f.path for f in findings] == ["$[0]", "$[1]"]


# =========================================================================== pydantic v2 cases


def test_int_to_str_coercion_is_type_changed():
    (f,) = diff_json({"qty": 2}, {"qty": "2"})
    assert (f.path, f.kind, f.severity) == ("$.qty", "type_changed", ERROR)
    assert "serialized as a string" in f.hint


def test_str_to_int_is_type_changed():
    (f,) = diff_json({"zip": "02134"}, {"zip": 2134})
    assert f.kind == "type_changed"


def test_none_vs_missing_exclude_none():
    """v1 returned "nickname": null, v2 with exclude_none drops the key."""
    (f,) = diff_json({"id": 1, "nickname": None}, {"id": 1})
    assert (f.path, f.kind, f.severity) == ("$.nickname", "type_changed", ERROR)
    assert f.expected is None and f.actual is MISSING
    assert "omitted instead of null" in f.hint


def test_missing_vs_none_exclude_unset_reverse():
    """v1 excluded unset fields, v2 now emits null: an extra key, a warning."""
    (f,) = diff_json({"id": 1}, {"id": 1, "nickname": None})
    assert (f.kind, f.severity) == ("extra_key", WARN)


def test_null_to_value_is_type_changed():
    (f,) = diff_json({"a": None}, {"a": 0})
    assert f.kind == "type_changed"


def test_422_error_shape_change():
    v1 = {"detail": [{"loc": ["body", "qty"], "msg": "field required", "type": "value_error.missing"}]}
    v2 = {
        "detail": [
            {
                "type": "missing",
                "loc": ["body", "qty"],
                "msg": "Field required",
                "input": {"sku": "A1"},
            }
        ]
    }
    got = kinds(diff_json(v1, v2))
    assert ("$.detail[0].msg", "value_changed", ERROR) in got
    assert ("$.detail[0].type", "value_changed", ERROR) in got
    assert ("$.detail[0].input", "extra_key", WARN) in got
    (msg,) = [f for f in diff_json(v1, v2) if f.path == "$.detail[0].msg"]
    assert msg.hint == "only letter case changed"


def test_datetime_z_vs_offset_same_instant():
    (f,) = diff_json({"at": "2026-01-01T10:00:00+00:00"}, {"at": "2026-01-01T10:00:00Z"})
    assert (f.kind, f.severity) == ("value_changed", ERROR)
    assert "same instant" in f.hint


def test_datetime_precision_change():
    (f,) = diff_json({"at": "2026-01-01T10:00:00.123000"}, {"at": "2026-01-01T10:00:00.123"})
    assert "same instant" in f.hint


def test_datetime_naive_vs_aware():
    (f,) = diff_json({"at": "2026-01-01T10:00:00"}, {"at": "2026-01-01T10:00:00Z"})
    assert "timezone awareness" in f.hint


def test_datetime_real_change_has_no_same_instant_hint():
    (f,) = diff_json({"at": "2026-01-01T10:00:00Z"}, {"at": "2026-01-01T11:00:00Z"})
    assert f.hint is None


def test_decimal_float_to_string():
    """Pydantic v1 dumped Decimal as a JSON number, v2 dumps a string."""
    (f,) = diff_json({"price": 12.5}, {"price": "12.50"})
    assert (f.kind, f.severity) == ("type_changed", ERROR)
    assert "serialized as a string" in f.hint


def test_decimal_string_format_change():
    (f,) = diff_json({"price": "12.5"}, {"price": "12.50"})
    assert f.kind == "value_changed"
    assert "Decimal places" in f.hint


def test_express5_query_parser_bracket_keys_hint():
    """Express 5's 'simple' query parser leaves `filter[name]` un-nested."""
    findings = diff_json(
        {"query": {"filter": {"active": "true", "name": "saif"}}},
        {"query": {"filter[name]": "saif"}},
    )
    by_kind = {f.kind: f for f in findings}
    assert by_kind["missing_key"].path == "$.query.filter"
    assert "simple' query parser" in by_kind["missing_key"].hint
    assert "query parser', 'extended'" in by_kind["missing_key"].hint
    assert by_kind["extra_key"].hint == by_kind["missing_key"].hint


def test_bracket_keys_without_matching_subkey_have_no_express_hint():
    findings = diff_json(
        {"query": {"filter": {"active": "true"}}},
        {"query": {"filter[name]": "saif"}},
    )
    assert all(f.hint is None for f in findings)


def test_express5_wildcard_param_segments_hint():
    """path-to-regexp v8 returns a wildcard param as an array of segments."""
    (f,) = diff_json({"path": "images/photo.png"}, {"path": ["images", "photo.png"]})
    assert (f.kind, f.severity) == ("type_changed", ERROR)
    assert "wildcard param is now an array of path segments" in f.hint
    assert "join('/')" in f.hint


def test_string_to_unrelated_array_has_no_wildcard_hint():
    (f,) = diff_json({"path": "images/photo.png"}, {"path": ["images", "other.png"]})
    assert f.kind == "type_changed"
    assert f.hint is None


def test_number_format_int_vs_float_is_warn():
    (f,) = diff_json({"n": 1}, {"n": 1.0})
    assert (f.kind, f.severity) == ("number_format_changed", WARN)


def test_number_value_change_is_error():
    (f,) = diff_json({"n": 1}, {"n": 1.5})
    assert (f.kind, f.severity) == ("value_changed", ERROR)


def test_large_int_vs_float_precision():
    assert kinds(diff_json({"n": 2**53 + 1}, {"n": float(2**53 + 1)})) == [("$.n", "value_changed", ERROR)]


# =========================================================================== unordered arrays


def test_unordered_arrays_ignore_order():
    opts = DiffOptions.build(unordered=["$.tags"])
    assert diff_json({"tags": ["a", "b", "b"]}, {"tags": ["b", "a", "b"]}, opts) == []


def test_unordered_arrays_multiset_counts():
    opts = DiffOptions.build(unordered=["$.tags"])
    got = kinds(diff_json({"tags": ["a", "b", "b"]}, {"tags": ["a", "b", "c"]}, opts))
    assert got == [("$.tags[*]", "missing_item", ERROR), ("$.tags[*]", "extra_item", ERROR)]


def test_unordered_arrays_with_wildcard_and_objects():
    opts = DiffOptions.build(unordered=["$.orders[*].items"])
    e = {"orders": [{"items": [{"sku": "A"}, {"sku": "B"}]}]}
    a = {"orders": [{"items": [{"sku": "B"}, {"sku": "A"}]}]}
    assert diff_json(e, a, opts) == []


def test_unordered_arrays_respect_mask_inside_items():
    mask = Mask.of(["$.items[*].updated_at"])
    opts = DiffOptions.build(mask=mask, unordered=["$.items"])
    e = {"items": [{"id": 1, "updated_at": "x"}, {"id": 2, "updated_at": "y"}]}
    a = {"items": [{"id": 2, "updated_at": "q"}, {"id": 1, "updated_at": "r"}]}
    assert diff_json(e, a, opts) == []


# =========================================================================== mask


def test_mask_skips_path_with_wildcard_index():
    mask = Mask.of(["$.items[*].updated_at"])
    e = {"items": [{"updated_at": "1", "p": 1}, {"updated_at": "2", "p": 2}]}
    a = {"items": [{"updated_at": "3", "p": 1}, {"updated_at": "4", "p": 2}]}
    assert diff_json(e, a, DiffOptions(mask=mask)) == []


def test_mask_covers_subtree():
    mask = Mask.of(["$.meta"])
    assert diff_json({"meta": {"a": 1}, "x": 1}, {"meta": {"b": [2]}, "x": 1}, DiffOptions(mask=mask)) == []


def test_mask_prefix_must_be_on_segment_boundary():
    mask = Mask.of(["$.id"])
    (f,) = diff_json({"identity": 1}, {"identity": 2}, DiffOptions(mask=mask))
    assert f.path == "$.identity"


def test_mask_covers_missing_and_extra_keys():
    mask = Mask.of(["$.trace", "$.request_id"])
    assert diff_json({"trace": 1}, {"request_id": "x"}, DiffOptions(mask=mask)) == []


def test_mask_key_wildcard():
    mask = Mask.of(["$.*.etag"])
    assert diff_json({"a": {"etag": 1}, "b": {"etag": 2}}, {"a": {"etag": 3}, "b": {"etag": 4}}, DiffOptions(mask=mask)) == []


def test_mask_route_scope():
    mask = Mask()
    mask.add("$.id", "POST /orders")
    e, a = {"id": 1}, {"id": 2}
    assert diff_json(e, a, DiffOptions(mask=mask, route="POST /orders")) == []
    assert len(diff_json(e, a, DiffOptions(mask=mask, route="GET /users/{id}"))) == 1


def test_mask_from_data_accepts_strings_and_entries():
    mask = Mask.from_data({"paths": ["$.a", {"path": "header:date", "scope": "*"}]})
    assert mask.masks("$.a.b") and mask.masks("header:date") and not mask.masks("$.b")


def test_mask_never_hides_status():
    mask = Mask.of(["$"])
    findings = diff_responses(resp(200, {"a": 1}), resp(500, {"a": 2}), DiffOptions(mask=mask))
    assert kinds(findings) == [("status", "status_changed", ERROR)]


# =========================================================================== headers


def test_content_type_charset_param_is_warn():
    findings = diff_headers({"content-type": "application/json"}, {"content-type": "application/json; charset=utf-8"})
    assert kinds(findings) == [("header:content-type", "header_params_changed", WARN)]


def test_content_type_param_order_and_case_ignored():
    e = {"content-type": "text/plain; charset=UTF-8; format=flowed"}
    a = {"content-type": "Text/Plain; format=flowed; charset=utf-8"}
    assert diff_headers(e, a) == []


def test_content_type_media_change_is_error():
    (f,) = diff_headers({"content-type": "application/json"}, {"content-type": "text/plain"})
    assert (f.kind, f.severity) == ("header_changed", ERROR)


def test_location_loopback_port_ignored():
    e = {"location": "http://localhost:8000/orders/17"}
    a = {"location": "http://127.0.0.1:8001/orders/17"}
    assert diff_headers(e, a) == []
    (f,) = diff_headers(e, {"location": "/orders/18"})
    assert f.kind == "header_changed"


def test_cache_control_directive_order_ignored():
    assert diff_headers({"cache-control": "no-cache, private"}, {"cache-control": "private,no-cache"}) == []


def test_allow_header_set_compare_and_missing():
    assert diff_headers({"allow": "GET, POST"}, {"allow": "POST, GET"}) == []
    (f,) = diff_headers({"allow": "GET"}, {})
    assert (f.kind, f.severity) == ("header_missing", ERROR)


def test_www_authenticate_extra_is_error():
    (f,) = diff_headers({}, {"www-authenticate": "Bearer"})
    assert (f.kind, f.severity) == ("header_extra", ERROR)


def test_unlisted_headers_ignored_unless_strict():
    e = {"x-request-id": "a", "server": "uvicorn"}
    a = {"x-request-id": "b"}
    assert diff_headers(e, a) == []
    got = kinds(diff_headers(e, a, DiffOptions(strict_headers=True)))
    assert got == [("header:x-request-id", "header_changed", ERROR), ("header:server", "header_missing", ERROR)]


def test_strict_headers_respect_mask():
    opts = DiffOptions(mask=Mask.of(["header:date"]), strict_headers=True)
    assert diff_headers({"date": "Mon"}, {"date": "Tue"}, opts) == []


def test_strict_headers_never_compare_date():
    assert diff_headers({"date": "Mon"}, {"date": "Tue"}, DiffOptions(strict_headers=True)) == []


def test_strict_headers_ignore_transport():
    opts = DiffOptions(strict_headers=True)
    assert diff_headers({"content-length": "10"}, {"content-length": "12"}, opts) == []


# =========================================================================== cookies


def test_parse_set_cookie_drops_value():
    name, attrs = parse_set_cookie("sid=SECRET; Path=/; HttpOnly; SameSite=Lax; Max-Age=3600")
    assert name == "sid"
    assert attrs == {"path": "/", "httponly": True, "samesite": "lax", "max-age": True}
    assert "SECRET" not in str(attrs)


def test_cookie_value_change_ignored():
    assert diff_cookies(["sid=a; Path=/"], ["sid=b; Path=/"]) == []


def test_cookie_expiry_value_ignored_but_presence_compared():
    assert diff_cookies(["sid=a; Expires=Mon, 01 Jan 2026"], ["sid=b; Expires=Tue, 02 Jan 2026"]) == []
    (f,) = diff_cookies(["sid=a; Max-Age=10"], ["sid=b"])
    assert f.kind == "cookie_changed"


def test_cookie_attribute_change_is_error():
    (f,) = diff_cookies(["sid=a; HttpOnly; Secure"], ["sid=a; HttpOnly"])
    assert (f.path, f.kind, f.severity) == ("cookie:sid", "cookie_changed", ERROR)


def test_cookie_missing_and_extra():
    got = kinds(diff_cookies(["a=1", "b=2"], ["b=2", "c=3"]))
    assert got == [("cookie:a", "cookie_missing", ERROR), ("cookie:c", "cookie_extra", ERROR)]


def test_cookie_via_headers_list_value():
    e = {"set-cookie": ["a=1; Path=/", "b=2"]}
    a = {"set-cookie": "a=9; Path=/"}
    assert kinds(diff_headers(e, a)) == [("cookie:b", "cookie_missing", ERROR)]


# =========================================================================== non-json bodies


def test_text_body_exact_match():
    t = {"encoding": "text", "data": "hello world"}
    assert diff_body(t, dict(t)) == []
    (f,) = diff_body(t, {"encoding": "text", "data": "hello World"})
    assert f.kind == "body_changed" and "character 6" in f.hint


def test_base64_body_hash_compare():
    a = {"encoding": "base64", "data": "AAEC"}
    assert diff_body(a, {"encoding": "base64", "data": "AAEC"}) == []
    (f,) = diff_body(a, {"encoding": "base64", "data": "AAED"})
    assert f.kind == "body_changed" and str(f.expected).startswith("sha256:")


def test_json_became_text_is_encoding_change():
    (f,) = diff_body({"encoding": "json", "data": {"a": 1}}, {"encoding": "text", "data": "Internal Server Error"})
    assert (f.kind, f.severity) == ("body_encoding_changed", ERROR)


def test_empty_bodies_equal():
    assert diff_body({"encoding": "empty", "data": None}, None) == []


def test_whole_body_mask_for_text():
    opts = DiffOptions(mask=Mask.of(["$"]))
    assert diff_body({"encoding": "text", "data": "a"}, {"encoding": "text", "data": "b"}, opts) == []


# =========================================================================== full responses & serialization


def test_diff_responses_order_status_headers_body():
    e = resp(200, {"a": 1}, {"content-type": "application/json", "location": "/x"})
    a = resp(201, {"a": 2}, {"content-type": "application/json"})
    assert [f.path for f in diff_responses(e, a)] == ["status", "header:location", "$.a"]


def test_finding_to_dict_marks_missing():
    (f,) = diff_json({"a": None}, {})
    d = f.to_dict()
    assert d["expected_type"] == "null" and d["actual_type"] == "missing"
    assert "actual" not in d and d["expected"] is None


def test_finding_to_dict_compact_truncates_large_values():
    big = {"k": "x" * 500}
    (f,) = diff_json({"a": big}, {})
    assert isinstance(f.to_dict(compact=True)["expected"], str)
    assert f.to_dict()["expected"] == big


@pytest.mark.parametrize("tolerance", [0.0, 1e-9])
def test_float_tolerance_is_opt_in(tolerance):
    findings = diff_json({"price": 0.3}, {"price": 0.30000000000000004},
                         DiffOptions(float_tolerance=tolerance))
    assert kinds(findings) == [("$.price", "number_format_changed" if tolerance else "value_changed",
                                WARN if tolerance else ERROR)]


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_invalid_float_tolerance(value):
    with pytest.raises(ValueError, match="finite non-negative"):
        DiffOptions(float_tolerance=value)


def test_float_tolerance_keeps_large_changes_and_boolean_types():
    opts = DiffOptions(float_tolerance=0.01)
    assert has_errors(diff_json(1.0, 1.02, opts))
    assert has_errors(diff_json(True, 1, opts))
    assert has_errors(diff_json(10**400, 0.0, opts))
    assert has_errors(diff_json(float("inf"), float("-inf"), opts))
    assert diff_json(1, 1, opts) == []
    assert kinds(diff_json(1, 1.0, opts)) == [("$", "number_format_changed", WARN)]


def test_float_tolerance_unordered_matching_can_reassign_an_earlier_match():
    opts = DiffOptions.build(unordered=["$.items"], float_tolerance=0.11)
    # 0.1 can match either candidate; 0.0 can only match 0.05.
    findings = diff_json({"items": [0.1, 0.0]}, {"items": [0.05, 0.2]}, opts)
    assert not has_errors(findings)
    assert len(findings) == 2
    assert all(f.kind == "number_format_changed" for f in findings)
    assert has_errors(diff_json({"items": [0.1, 0.0]}, {"items": [0.2, 0.3]}, opts))
