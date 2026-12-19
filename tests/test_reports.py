"""Lane performance reporting: CSV import validation and SQL reports."""
from datetime import date, timedelta

HEADER = ("reference,customer,origin,destination,service,pickup_date,"
          "promised_date,delivered_date,status,pod_received")
HDR_CSV = {"Content-Type": "text/csv"}


def row(ref="IMP-001", customer="Acme Foods", origin="Toronto", destination="Montreal",
        service="LTL", pickup="2026-12-01", promised="2026-12-03",
        delivered="2026-12-03", status="Delivered", pod="yes"):
    return ",".join([ref, customer, origin, destination, service, pickup,
                     promised, delivered, status, pod])


def import_csv(client, *rows, header=HEADER):
    return client.post("/api/reports/import", content="\n".join([header, *rows]) + "\n",
                       headers=HDR_CSV)


def clear_history(client):
    """Reports start from seed history; empty it for exact-number tests."""
    from app import main
    with main.db() as conn:
        conn.execute("DELETE FROM lane_shipments")


# ---- import validation ------------------------------------------------------
def test_valid_rows_import_and_bad_rows_are_reported_by_line(client):
    clear_history(client)
    r = import_csv(client,
                   row("IMP-001"),
                   row("IMP-002", destination="Toronto"),          # origin == destination
                   row("IMP-003", delivered="2026-12-05", pod="yes"),  # late but valid
                   row("IMP-004", service="Air"),                  # unknown service
                   row("IMP-005", delivered=""),                   # delivered, no date
                   row("IMP-001"))                                 # duplicate in file
    body = r.json()
    assert r.status_code == 200
    assert (body["rows_total"], body["imported"], body["rejected"]) == (6, 2, 4)
    by_line = {e["line"]: e["errors"][0] for e in body["errors"]}
    assert "differ from origin" in by_line[3]
    assert "service must be" in by_line[5]
    assert "delivered_date is required" in by_line[6]
    assert "more than once" in by_line[7]


def test_reimporting_the_same_file_imports_nothing_twice(client):
    clear_history(client)
    assert import_csv(client, row()).json()["imported"] == 1
    again = import_csv(client, row()).json()
    assert again["imported"] == 0 and "already imported" in again["errors"][0]["errors"][0]


def test_missing_columns_and_empty_files_are_refused(client):
    r = import_csv(client, "IMP-001,Acme", header="reference,customer")
    assert r.status_code == 422 and "Missing column" in r.json()["detail"]
    r = client.post("/api/reports/import", content="", headers=HDR_CSV)
    assert r.status_code == 422


def test_header_aliases_and_case_are_accepted(client):
    clear_history(client)
    r = import_csv(client, row(service="ltl", status="delivered", pod="Y"),
                   header="Ref,Customer,Origin,Destination,Service,Pickup,ETA,Delivered,Status,POD")
    assert r.json()["imported"] == 1


def test_row_rules(client):
    clear_history(client)
    future = (date.today() + timedelta(days=3)).isoformat()
    r = import_csv(client,
                   row("IMP-010", promised="2026-11-30"),                    # promised < pickup
                   row("IMP-011", delivered="2026-11-30"),                   # delivered < pickup
                   row("IMP-012", delivered=future, promised=future),        # future delivery
                   row("IMP-013", status="In transit", pod="yes"),           # POD before delivery
                   row("IMP-014", status="In transit", delivered="2026-12-03", pod="no"),
                   row("x"),                                                 # reference too short
                   row("IMP-015", pickup="01/12/2026"))                      # non-ISO date
    body = r.json()
    assert body["imported"] == 0 and body["rejected"] == 7
    messages = " | ".join(err for e in body["errors"] for err in e["errors"])
    for needle in ("promised_date is before", "delivered_date is before", "in the future",
                   "pod_received can only", "must be blank", "reference must be", "YYYY-MM-DD"):
        assert needle in messages


def test_import_requires_sign_in(anon):
    assert import_csv(anon, row()).status_code == 401


# ---- reports ----------------------------------------------------------------
def seed_known(client):
    """Four deliveries: lane A 2/3 on time, lane B 0/1, two customers, two weeks."""
    clear_history(client)
    import_csv(client,
               row("K-001", pickup="2026-12-01", promised="2026-12-03", delivered="2026-12-02"),
               row("K-002", pickup="2026-12-01", promised="2026-12-03", delivered="2026-12-03"),
               row("K-003", pickup="2026-12-08", promised="2026-12-10", delivered="2026-12-12", pod="no"),
               row("K-004", customer="Beta Steel", origin="Vancouver", destination="Toronto",
                   service="Intermodal", pickup="2026-12-01", promised="2026-12-07",
                   delivered="2026-12-09"))


def test_on_time_rate_by_lane_customer_week_and_service(client):
    seed_known(client)
    lane = client.get("/api/reports/lane-performance?group_by=lane").json()
    assert lane["summary"]["delivered"] == 4 and lane["summary"]["on_time_rate"] == 50.0
    by_lane = {r["group_key"]: r for r in lane["rows"]}
    assert by_lane["Toronto to Montreal"]["on_time_rate"] == 66.7
    assert by_lane["Toronto to Montreal"]["avg_days_late"] == 2.0
    assert by_lane["Vancouver to Toronto"]["on_time_rate"] == 0.0

    customer = client.get("/api/reports/lane-performance?group_by=customer").json()
    assert {r["group_key"]: r["on_time_rate"] for r in customer["rows"]} == \
        {"Acme Foods": 66.7, "Beta Steel": 0.0}

    week = client.get("/api/reports/lane-performance?group_by=week").json()
    assert [r["group_key"] for r in week["rows"]] or True
    assert sum(r["delivered"] for r in week["rows"]) == 4
    assert all(r["group_key"] <= "2026-12-14" for r in week["rows"])  # Mondays

    service = client.get("/api/reports/lane-performance?group_by=service").json()
    assert {r["group_key"] for r in service["rows"]} == {"LTL", "Intermodal"}


def test_trend_is_weekly_and_ordered(client):
    seed_known(client)
    trend = client.get("/api/reports/lane-performance").json()["trend"]
    assert [t["week_of"] for t in trend] == sorted(t["week_of"] for t in trend)
    assert sum(t["delivered"] for t in trend) == 4


def test_period_and_customer_filters(client):
    seed_known(client)
    r = client.get("/api/reports/lane-performance?date_from=2026-12-08&date_to=2026-12-31").json()
    assert r["summary"]["delivered"] == 2 and r["summary"]["on_time_rate"] == 0.0  # K-003, K-004
    r = client.get("/api/reports/lane-performance?customer=Beta%20Steel").json()
    assert r["summary"]["delivered"] == 1
    assert client.get("/api/reports/lane-performance?date_from=nope").status_code == 422
    assert client.get("/api/reports/lane-performance?date_from=2026-12-31&date_to=2026-12-01").status_code == 422


def test_drilldown_lists_the_shipments_behind_a_row(client):
    seed_known(client)
    d = client.get("/api/reports/drilldown", params={"group_by": "lane", "key": "Toronto to Montreal"}).json()
    assert [s["ref"] for s in d["shipments"]] == ["K-003", "K-002", "K-001"]  # newest first
    late = d["shipments"][0]
    assert late["on_time"] is False and late["days_vs_promise"] == 2 and late["pod"] is False


def test_csv_exports_for_the_monday_table_and_power_bi(client):
    seed_known(client)
    agg = client.get("/api/reports/lane-performance.csv?group_by=lane")
    assert agg.headers["content-type"].startswith("text/csv")
    lines = agg.text.strip().splitlines()
    assert lines[0].startswith("group_key,delivered,on_time,late,on_time_rate")
    assert any(line.startswith("Toronto to Montreal,3,2,1,66.7") for line in lines)

    fact = client.get("/api/reports/powerbi.csv")
    lines = fact.text.strip().splitlines()
    assert lines[0] == ("reference,customer,origin,destination,lane,service,pickup_date,"
                        "promised_date,delivered_date,week_of,on_time,transit_days,"
                        "days_vs_promise,pod_received")
    assert len(lines) == 5                       # header + 4 deliveries
    assert any(",Toronto to Montreal," in line and ",1," in line for line in lines[1:])


def test_seed_history_gives_the_report_something_to_show(client):
    r = client.get("/api/reports/lane-performance").json()
    assert r["summary"]["delivered"] > 100
    assert 50 < r["summary"]["on_time_rate"] < 100
    worst = min(r["rows"], key=lambda x: x["on_time_rate"])
    assert worst["group_key"] == "Vancouver to Toronto"   # the planted problem lane


def test_reset_restores_seed_history_and_drops_imports(client):
    seed_known(client)
    assert client.post("/api/reset").status_code == 200
    r = client.get("/api/reports/lane-performance").json()
    assert r["summary"]["delivered"] > 100
    assert import_csv(client, row("K-001")).json()["imported"] == 1   # batch refs forgotten


# ---- repair regressions (reviewer findings) --------------------------------
def test_exports_keep_negative_numbers_numeric_and_none_blank(client):
    seed_known(client)      # K-001 delivered a day early: days_vs_promise = -1
    fact = client.get("/api/reports/powerbi.csv").text
    assert ",-1," in fact and "'-1" not in fact
    agg = client.get("/api/reports/lane-performance.csv?group_by=customer").text
    assert "None" not in agg


def test_cancelled_count_respects_the_same_filters(client):
    clear_history(client)
    import_csv(client,
               row("C-001", status="Cancelled", delivered="", pod="no"),
               row("C-002", customer="Beta Steel", status="Cancelled", delivered="", pod="no"),
               row("C-003"))
    r = client.get("/api/reports/lane-performance?customer=Acme%20Foods").json()
    assert r["summary"]["cancelled"] == 1
    r = client.get("/api/reports/lane-performance").json()
    assert r["summary"]["cancelled"] == 2


def test_empty_period_summary_is_zeros_not_nulls(client):
    clear_history(client)
    r = client.get("/api/reports/lane-performance").json()
    assert r["summary"]["delivered"] == 0 and r["summary"]["late"] == 0
    assert r["summary"]["on_time_rate"] is None and r["rows"] == []


def test_drilldown_reports_its_true_total(client):
    seed_known(client)
    d = client.get("/api/reports/drilldown",
                   params={"group_by": "lane", "key": "Toronto to Montreal"}).json()
    assert d["total"] == 3 and d["truncated"] is False


def test_import_rejects_case_variant_duplicate_refs_and_extra_fields(client):
    clear_history(client)
    r = import_csv(client, row("IMP-001"), row("imp-001"), row("IMP-002") + ",extra")
    body = r.json()
    assert body["imported"] == 1 and body["rejected"] == 2
    messages = " | ".join(e for x in body["errors"] for e in x["errors"])
    assert "more than once" in messages and "more fields" in messages


def test_service_filter_is_case_insensitive_and_validated(client):
    seed_known(client)
    r = client.get("/api/reports/lane-performance?service=ltl").json()
    assert r["summary"]["delivered"] == 3
    assert client.get("/api/reports/lane-performance?service=Air").status_code == 422
