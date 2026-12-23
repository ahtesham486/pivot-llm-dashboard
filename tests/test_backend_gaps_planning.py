"""Area B: planning/dashboard/analytics/creation/stories/content-bank/planner."""

from datetime import UTC, datetime, timedelta

from tests.conftest import register

BASE = "/api/v1"


def future(days=2, hours=0):
    return (datetime.now(UTC) + timedelta(days=days, hours=hours)).isoformat()


def past(days=2):
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


async def make_event(client, headers, **overrides):
    body = {"title": "Post A", "starts_at": future(), "platform": "tiktok", "type": "post"}
    body.update(overrides)
    return await client.post(f"{BASE}/calendar/events", headers=headers, json=body)


# ------------------------------------------------------------------- calendar
async def test_calendar_create_get_patch_delete(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calcrud")
    created = await make_event(client, headers, description="hello", idea_id="idea-1")
    assert created.status_code == 201, created.text
    event = created.json()
    assert event["platform"] == "tiktok" and event["state"] == "planned"
    assert event["idea_id"] == "idea-1"

    got = await client.get(f"{BASE}/calendar/events/{event['id']}", headers=headers)
    assert got.status_code == 200 and got.json()["title"] == "Post A"

    patched = await client.patch(
        f"{BASE}/calendar/events/{event['id']}",
        headers=headers,
        json={"title": "Post B", "platform": "youtube"},
    )
    assert patched.status_code == 200 and patched.json()["title"] == "Post B"
    assert patched.json()["platform"] == "youtube"

    deleted = await client.delete(f"{BASE}/calendar/events/{event['id']}", headers=headers)
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True
    missing = await client.get(f"{BASE}/calendar/events/{event['id']}", headers=headers)
    assert missing.status_code == 404


async def test_calendar_requires_timezone_and_valid_platform(harness):
    client, _, _ = harness
    headers, _ = await register(client, "caltz")
    naive = await make_event(client, headers, starts_at="2030-01-01T10:00:00")
    assert naive.status_code == 422
    bad = await make_event(client, headers, platform="myspace")
    assert bad.status_code == 422
    for platform in ("instagram", "youtube", "linkedin", "x"):
        ok = await make_event(
            client, headers, platform=platform, starts_at=future(days=10), force=True
        )
        assert ok.status_code == 201, ok.text


async def test_calendar_conflict_409_and_force(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calconflict")
    start = future(days=3)
    first = await make_event(client, headers, starts_at=start)
    assert first.status_code == 201
    clash = await make_event(client, headers, title="Clash", starts_at=start)
    assert clash.status_code == 409, clash.text
    forced = await make_event(client, headers, title="Clash", starts_at=start, force=True)
    assert forced.status_code == 201
    assert first.json()["id"] in forced.json()["conflicts"]
    # Reminder/task at the same time do not conflict with posts.
    task = await make_event(client, headers, title="Task", starts_at=start, type="task")
    assert task.status_code == 201


async def test_calendar_range_filter_pagination_grouping(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calrange")
    await make_event(client, headers, title="Soon", starts_at=future(days=1))
    await make_event(client, headers, title="Later", starts_at=future(days=30), force=True)
    await make_event(
        client,
        headers,
        title="Remind",
        starts_at=future(days=1, hours=3),
        type="reminder",
        force=True,
    )
    ranged = await client.get(
        f"{BASE}/calendar/events",
        headers=headers,
        params={"from": future(days=0), "to": future(days=7), "timezone": "Asia/Karachi"},
    )
    assert ranged.status_code == 200
    data = ranged.json()
    assert data["total"] == 2 and data["timezone"] == "Asia/Karachi"
    assert data["groups"] and all(item["local_date"] for item in data["items"])

    filtered = await client.get(
        f"{BASE}/calendar/events", headers=headers, params={"type": "reminder"}
    )
    assert filtered.json()["total"] == 1
    page = await client.get(
        f"{BASE}/calendar/events", headers=headers, params={"limit": 1, "offset": 1}
    )
    assert page.json()["total"] == 3 and len(page.json()["items"]) == 1


async def test_calendar_computed_states_and_cancel(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calstate")
    missed = await make_event(client, headers, title="Old", starts_at=past(days=1))
    assert missed.json()["state"] == "missed"
    due = await make_event(
        client,
        headers,
        title="Now",
        starts_at=past(days=0) if False else (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        ends_at=future(days=0, hours=1),
        force=True,
    )
    assert due.json()["state"] == "due"
    published = await make_event(
        client,
        headers,
        title="Done",
        starts_at=past(days=3),
        status="published",
        force=True,
    )
    assert published.json()["state"] == "published"
    cancelled = await client.post(
        f"{BASE}/calendar/events/{missed.json()['id']}/cancel", headers=headers
    )
    assert cancelled.json()["state"] == "cancelled"
    assert cancelled.json()["status"] == "cancelled"


async def test_calendar_recurrence_expansion(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calrecur")
    created = await make_event(
        client,
        headers,
        title="Weekly",
        starts_at=future(days=1),
        recurrence="weekly",
        recurrence_count=4,
    )
    assert created.status_code == 201, created.text
    listed = await client.get(
        f"{BASE}/calendar/events",
        headers=headers,
        params={"from": future(days=0), "to": future(days=40)},
    )
    items = listed.json()["items"]
    assert len(items) == 4
    assert [item["occurrence_index"] for item in items] == [0, 1, 2, 3]


async def test_calendar_upcoming_reminders_and_remind(harness):
    client, _, _ = harness
    headers, _ = await register(client, "calremind")
    await make_event(client, headers, title="Soon post", starts_at=future(days=2))
    reminder = await make_event(
        client,
        headers,
        title="Due reminder",
        starts_at=(datetime.now(UTC) - timedelta(minutes=10)).isoformat(),
        type="reminder",
        force=True,
    )
    upcoming = await client.get(f"{BASE}/calendar/upcoming", headers=headers, params={"days": 7})
    assert upcoming.status_code == 200 and upcoming.json()["total"] >= 1

    due = await client.get(f"{BASE}/calendar/reminders", headers=headers)
    assert due.json()["total"] == 1
    assert due.json()["items"][0]["title"] == "Due reminder"

    note = await client.post(
        f"{BASE}/calendar/events/{reminder.json()['id']}/remind", headers=headers, json={}
    )
    assert note.status_code == 201, note.text
    assert note.json()["kind"] == "notification"
    assert note.json()["event_id"] == reminder.json()["id"]


async def test_calendar_from_planner_slot_and_story(harness):
    client, _, _ = harness
    headers, _ = await register(client, "callink")
    slot_event = await client.post(
        f"{BASE}/calendar/events/from-planner-slot",
        headers=headers,
        json={
            "planner_slot_id": "slot-1",
            "title": "Slot post",
            "starts_at": future(days=4),
            "platform": "tiktok",
        },
    )
    assert slot_event.status_code == 201, slot_event.text
    assert slot_event.json()["planner_slot_id"] == "slot-1"
    assert slot_event.json()["source"] == "planner_slot"

    story_event = await client.post(
        f"{BASE}/calendar/events/from-story",
        headers=headers,
        json={"story_id": "story-9", "starts_at": future(days=5), "platform": "instagram"},
    )
    assert story_event.status_code == 201
    assert story_event.json()["story_id"] == "story-9"


# ------------------------------------------------------------------ dashboard
async def test_dashboard_v2_shape_honest_unavailable(harness):
    client, _, _ = harness
    headers, _ = await register(client, "dashv2")
    await make_event(client, headers)
    response = await client.get(f"{BASE}/dashboard/v2", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    for key in (
        "numbers",
        "pivot_score",
        "invoices",
        "trends",
        "reports",
        "sync",
        "jobs",
        "niche",
        "objective",
    ):
        assert key in data
    assert data["numbers"]["upcoming_calendar_events"] == 1
    assert data["pivot_score"]["status"] == "unavailable"
    assert data["pivot_score"]["score"] is None and data["pivot_score"]["reason"]
    assert data["invoices"]["total"] == 0 and data["invoices"]["source"]
    assert data["objective"] == {"current": "both", "default": "both", "source": "default"}
    assert data["niche"]["status"] == "unavailable"


# ------------------------------------------------------------------ analytics
async def test_analytics_empty_explanation_and_provenance(harness):
    client, _, _ = harness
    headers, _ = await register(client, "analytics1")
    response = await client.get(
        f"{BASE}/analytics/summary",
        headers=headers,
        params={"from": "2026-01-01", "to": "2026-02-01", "platform": "tiktok"},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["counts"]["posts_in_range"] == 0
    assert data["empty_state"]["reason"] == "no_posts_ingested"
    assert data["empty_state"]["explanation"]
    assert data["platform_provenance"]["tiktok"]["source"] == "unavailable"
    assert data["pivot_score"]["status"] == "unavailable"
    assert data["time_series"] == []


async def test_analytics_csv_export(harness):
    client, _, _ = harness
    headers, _ = await register(client, "analyticscsv")
    response = await client.get(f"{BASE}/analytics/export.csv", headers=headers)
    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert response.text.splitlines()[0] == "date,platform,posts,engagement,views"


# ------------------------------------------------------------------- creation
async def test_creation_v2_types_tone_platform_history_quota(harness):
    client, _, _ = harness
    headers, _ = await register(client, "creation1")
    for kind in ("script", "caption", "hook", "cta", "carousel", "reel"):
        response = await client.post(
            f"{BASE}/creation/v2",
            headers=headers,
            json={
                "type": kind,
                "tone": "funny",
                "platform": "tiktok",
                "brief": "my morning routine saves an hour",
            },
        )
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["type"] == kind and data["platform"] == "tiktok"
        assert data["objective"] == "both" and data["is_draft"] is True
        assert data["evidence_label"] == "brief_only_no_evidence"
        assert "morning routine" in str(data["sections"])

    history = await client.get(f"{BASE}/creation/history", headers=headers)
    assert history.json()["total"] == 6
    first_id = history.json()["items"][0]["id"]
    got = await client.get(f"{BASE}/creation/{first_id}", headers=headers)
    assert got.status_code == 200 and got.json()["result"]["sections"]

    quota = await client.get(f"{BASE}/creation/quota", headers=headers)
    assert quota.json()["used_this_month"] == 6
    assert quota.json()["remaining"] == quota.json()["limit_this_month"] - 6


async def test_creation_v2_evidence_labels_and_validation(harness):
    client, _, _ = harness
    headers, _ = await register(client, "creation2")
    response = await client.post(
        f"{BASE}/creation/v2",
        headers=headers,
        json={
            "type": "hook",
            "tone": "educational",
            "platform": "instagram",
            "objective": "engagement",
            "brief": "budget meals",
            "evidence_refs": [
                {"ref": "post-1", "label": "own_top_post"},
                {"ref": "trend-2", "label": "trend"},
            ],
        },
    )
    data = response.json()
    assert data["evidence_label"] == "creator_supplied_evidence"
    assert data["confidence"] > 0.3 and len(data["evidence"]) == 2
    bad = await client.post(
        f"{BASE}/creation/v2",
        headers=headers,
        json={"type": "poem", "brief": "x"},
    )
    assert bad.status_code == 422


# -------------------------------------------------------------------- stories
async def test_stories_generate_feedback_platform_and_schedule(harness):
    client, _, _ = harness
    headers, _ = await register(client, "stories1")
    response = await client.post(
        f"{BASE}/stories/v2/generate",
        headers=headers,
        json={
            "count": 3,
            "platform": "tiktok",
            "objective": "followers",
            "instruction": "show the studio setup",
        },
    )
    assert response.status_code == 201, response.text
    data = response.json()
    assert len(data["stories"]) == 3
    assert all(s["platform"] == "tiktok" for s in data["stories"])
    assert "studio setup" in data["stories"][0]["text"]
    assert data["quota"]["used_today"] == 1

    story_id = data["stories"][0]["id"]
    scheduled = await client.post(
        f"{BASE}/stories/{story_id}/schedule",
        headers=headers,
        json={"starts_at": future(days=1)},
    )
    assert scheduled.status_code == 201, scheduled.text
    assert scheduled.json()["calendar_event"]["story_id"] == story_id


async def test_stories_quota_429(harness):
    client, _, _ = harness
    headers, _ = await register(client, "storiesquota")
    for _ in range(5):
        ok = await client.post(f"{BASE}/stories/v2/generate", headers=headers, json={"count": 1})
        assert ok.status_code == 201, ok.text
    blocked = await client.post(f"{BASE}/stories/v2/generate", headers=headers, json={"count": 1})
    assert blocked.status_code == 429, blocked.text


async def test_stories_outcome_and_streak(harness):
    client, _, _ = harness
    headers, _ = await register(client, "storiesstreak")
    empty = await client.get(f"{BASE}/stories/streak", headers=headers)
    assert empty.json()["streak_days"] == 0
    assert "published" in empty.json()["definition"]

    for days_ago in (1, 0):
        outcome = await client.post(
            f"{BASE}/stories/story-x/outcome",
            headers=headers,
            json={
                "published": True,
                "published_at": (datetime.now(UTC) - timedelta(days=days_ago)).isoformat(),
                "metrics": {"views": 120},
            },
        )
        assert outcome.status_code == 201, outcome.text
        assert outcome.json()["learning_loop"]
    streak = await client.get(f"{BASE}/stories/streak", headers=headers)
    assert streak.json()["streak_days"] == 2


# --------------------------------------------------------------- content bank
async def test_content_bank_manual_filter_search_sort(harness):
    client, _, _ = harness
    headers, _ = await register(client, "bank1")
    created = await client.post(
        f"{BASE}/content-bank/manual",
        headers=headers,
        json={"title": "Zebra idea", "platform": "tiktok", "format": "reel"},
    )
    assert created.status_code == 201, created.text
    await client.post(
        f"{BASE}/content-bank/manual",
        headers=headers,
        json={"title": "Alpha idea", "platform": "instagram"},
    )
    manual = await client.get(
        f"{BASE}/content-bank/v2", headers=headers, params={"source": "manual"}
    )
    assert manual.json()["total"] == 2
    daily = await client.get(
        f"{BASE}/content-bank/v2", headers=headers, params={"source": "daily3"}
    )
    assert daily.json()["total"] == 0
    searched = await client.get(
        f"{BASE}/content-bank/v2", headers=headers, params={"search": "zebra"}
    )
    assert searched.json()["total"] == 1
    by_title = await client.get(
        f"{BASE}/content-bank/v2", headers=headers, params={"sort": "title"}
    )
    assert by_title.json()["items"][0]["title"] == "Alpha idea"


async def test_content_bank_bulk_archive_schedule_delete_outcome(harness):
    client, _, _ = harness
    headers, _ = await register(client, "bankbulk")
    ids = []
    for title in ("One", "Two", "Three"):
        created = await client.post(
            f"{BASE}/content-bank/manual", headers=headers, json={"title": title}
        )
        ids.append(created.json()["id"])

    archived = await client.post(
        f"{BASE}/content-bank/bulk",
        headers=headers,
        json={"action": "archive", "ids": [ids[0]]},
    )
    assert archived.json()["succeeded"] == 1
    archived_list = await client.get(
        f"{BASE}/content-bank/v2", headers=headers, params={"source": "archived"}
    )
    assert archived_list.json()["total"] == 1

    scheduled = await client.post(
        f"{BASE}/content-bank/bulk",
        headers=headers,
        json={"action": "schedule", "ids": [ids[1]], "scheduled_at": future(days=2)},
    )
    assert scheduled.json()["results"][0]["calendar_event_id"]

    deleted = await client.post(
        f"{BASE}/content-bank/bulk",
        headers=headers,
        json={"action": "delete", "ids": [ids[2], "missing-id"]},
    )
    assert deleted.json()["succeeded"] == 1
    assert deleted.json()["results"][1]["ok"] is False

    outcome = await client.post(
        f"{BASE}/content-bank/{ids[1]}/outcome",
        headers=headers,
        json={"published": True, "metrics": {"views": 500, "likes": 40}},
    )
    assert outcome.status_code == 201
    assert outcome.json()["idea_id"] == ids[1]


# -------------------------------------------------------------------- planner
async def test_planner_validate_tiktok_and_evidence_labels(harness):
    client, _, _ = harness
    headers, _ = await register(client, "planner1")
    response = await client.post(
        f"{BASE}/planner/v2/validate",
        headers=headers,
        json={
            "platforms": ["instagram", "tiktok"],
            "slots": [
                {
                    "starts_at": future(days=1),
                    "platform": "tiktok",
                    "format": "reel",
                    "evidence_refs": ["trend-1"],
                },
                {"starts_at": future(days=2), "platform": "instagram", "format": "carousel"},
            ],
        },
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["valid"] is True and data["objective"] == "both"
    assert data["slots"][0]["platform"] == "tiktok"
    assert data["slots"][0]["evidence_label"] == "creator_supplied_evidence"
    assert data["slots"][1]["evidence_label"] == "needs_evidence"

    bad = await client.post(
        f"{BASE}/planner/v2/validate",
        headers=headers,
        json={"platforms": ["myspace"], "slots": []},
    )
    assert bad.status_code == 422


async def test_planner_single_source_and_slot_actions(harness):
    client, _, _ = harness
    headers, _ = await register(client, "planner2")
    contract = await client.get(f"{BASE}/planner/v2/single-source", headers=headers)
    assert contract.status_code == 200
    assert contract.json()["source_of_truth"] == "planner"
    assert contract.json()["conflict_winner"] == "planner"

    rescheduled = await client.post(
        f"{BASE}/planner/v2/slots/slot-42/reschedule",
        headers=headers,
        json={"starts_at": future(days=3), "platform": "tiktok"},
    )
    assert rescheduled.status_code == 201, rescheduled.text
    assert rescheduled.json()["calendar_event_id"]

    cancelled = await client.post(
        f"{BASE}/planner/v2/slots/slot-42/cancel", headers=headers, json={}
    )
    assert cancelled.status_code == 201
    assert cancelled.json()["action"] == "cancel"
    assert cancelled.json()["cancelled_calendar_event_ids"]


async def test_tenant_isolation(harness):
    client, _, _ = harness
    headers_a, _ = await register(client, "tenant-a")
    headers_b, _ = await register(client, "tenant-b")
    created = await make_event(client, headers_a)
    event_id = created.json()["id"]
    other = await client.get(f"{BASE}/calendar/events/{event_id}", headers=headers_b)
    assert other.status_code == 404
    listed = await client.get(f"{BASE}/calendar/events", headers=headers_b)
    assert listed.json()["total"] == 0
