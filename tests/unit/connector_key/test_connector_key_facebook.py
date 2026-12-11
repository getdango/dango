"""tests/unit/connector_key/test_connector_key_facebook.py

Primary-key contract for the vendored Facebook Ads connector: the Facebook SDK and Graph API objects are replaced with
`export_all_data()` payloads in the shape the API returns (ids as strings) and load through real dlt.
"""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests.factories.connector_contract import KeyCase, assert_key_contract
from tests.factories.sdk_fakes import FACEBOOK_MODULES, fake_sdk

FB_PKG = "dango.ingestion.dlt_sources.facebook_ads"


def _fb_sdk():
    return fake_sdk(FACEBOOK_MODULES, FB_PKG)


RESOURCES = ("campaigns", "ads", "ad_sets", "ad_creatives", "facebook_insights")


def _obj(data: dict) -> SimpleNamespace:
    return SimpleNamespace(export_all_data=lambda: dict(data))


class _FakeAccount:
    def __init__(self, rev: int, ids: tuple[str, ...]):
        self.rev, self.ids = rev, ids

    def _entities(self, **_kw):
        return [
            _obj({"id": i, "name": f"n{'x' if self.rev else ''}-{i}", "status": "ACTIVE"})
            for i in self.ids
        ]

    get_campaigns = get_ads = get_ad_sets = get_ad_creatives = _entities

    def get_insights(self, params, is_async):
        return params


def _insight_rows(params: dict, rev: int, ids: tuple[str, ...]) -> list[SimpleNamespace]:
    day = params["time_ranges"][0]["since"]
    return [
        _obj(
            {
                "campaign_id": "10",
                "adset_id": "20",
                "ad_id": i,
                "date_start": day,
                "date_stop": day,
                "impressions": "200" if rev else "100",
                "clicks": "5",
                "actions": [{"action_type": "link_click", "value": "3"}],
            }
        )
        for i in ids
    ]


def _case(ids: tuple[str, ...]) -> KeyCase:
    @contextmanager
    def open_(rev):
        account = _FakeAccount(rev, ids)

        def job(params):
            return SimpleNamespace(get_result=lambda: _insight_rows(params, rev, ids))

        with _fb_sdk():
            fb_module = importlib.import_module(FB_PKG)
            fb_module.get_ads_account = lambda *a, **k: account
            fb_module.execute_job = job
            source = fb_module.facebook_ads_combined(
                account_id="act_1",
                access_token="tok",
                initial_load_past_days=3,
                attribution_window_days_lag=3,  # re-fetches the last days, so changed rows come back
            )
            yield source.with_resources(*RESOURCES)

    return KeyCase(
        id=f"facebook_ads[{len(ids)} ads]",
        open=open_,
        pk=dict.fromkeys(("campaigns", "ads", "ad_sets", "ad_creatives"), ("id",))
        | {"facebook_insights": ("campaign_id", "adset_id", "ad_id", "date_start")},
        disposition=dict.fromkeys(("campaigns", "ads", "ad_sets", "ad_creatives"), "replace")
        | {"facebook_insights": "merge"},
        probes=(
            ("ads", "id", "name", "nx-31"),  # replace: the table follows the source
            ("facebook_insights", "ad_id", "impressions", 200),  # merge: updated in place
        ),
    )


@pytest.mark.unit
class TestFacebookAdsKeyContract:
    def test_entities_and_daily_insights_keys_exist_and_dedup(self, tmp_path):
        state = assert_key_contract(_case(("31", "32")), tmp_path)
        assert state["facebook_insights"].rows >= 2

    def test_string_ids_are_stored_as_bigint_key_columns(self, tmp_path):
        state = assert_key_contract(_case(("31",)), tmp_path)
        assert {"campaign_id", "adset_id", "ad_id", "date_start"} <= set(
            state["facebook_insights"].columns
        )


# B08: a breakdown preset returns one row per breakdown value for an ad and day
BREAKDOWN_PRESETS = {
    "ads_insights_age_and_gender": [
        {"age": "18-24", "gender": "female"},
        {"age": "18-24", "gender": "male"},
        {"age": "25-34", "gender": "female"},
    ],
    "ads_insights_country": [{"country": "US"}, {"country": "DE"}, {"country": "unknown"}],
    "ads_insights_platform_and_device": [
        {
            "publisher_platform": "facebook",
            "platform_position": "feed",
            "impression_device": "iphone",
        },
        {
            "publisher_platform": "facebook",
            "platform_position": "feed",
            "impression_device": "ipad",
        },
        {
            "publisher_platform": "instagram",
            "platform_position": "feed",
            "impression_device": "iphone",
        },
    ],
    "ads_insights_region": [{"region": "Bavaria"}, {"region": "Berlin"}],
    "ads_insights_dma": [{"dma": "New York"}, {"dma": "Boston"}],
    "ads_insights_hourly_advertiser": [
        {"hourly_stats_aggregated_by_advertiser_time_zone": "00:00:00 - 00:59:59"},
        {"hourly_stats_aggregated_by_advertiser_time_zone": "01:00:00 - 01:59:59"},
    ],
}


def _breakdown_rows(params: dict, values: list[dict]) -> list[SimpleNamespace]:
    day = params["time_ranges"][0]["since"]
    base = {"campaign_id": "10", "adset_id": "20", "ad_id": "31", "date_start": day}
    return [
        _obj({**base, "date_stop": day, "impressions": str(100 + n), **extra})
        for n, extra in enumerate(values)
    ]


@pytest.mark.unit
@pytest.mark.parametrize("function", ["facebook_ads_combined", "facebook_insights_source"])
@pytest.mark.parametrize("preset", sorted(BREAKDOWN_PRESETS))
def test_breakdown_rows_are_not_collapsed(tmp_path, function: str, preset: str) -> None:
    from tests.factories.connector_contract import loaded_tables, make_pipeline

    values = BREAKDOWN_PRESETS[preset]
    days = 3
    account = _FakeAccount(0, ("31",))

    def job(params):
        return SimpleNamespace(get_result=lambda: _breakdown_rows(params, values))

    pipeline = make_pipeline(tmp_path)
    with _fb_sdk():
        fb_module = importlib.import_module(FB_PKG)
        fb_module.get_ads_account = lambda *a, **k: account
        fb_module.execute_job = job
        source = getattr(fb_module, function)(
            account_id="act_1",
            access_token="tok",
            initial_load_past_days=days - 1,
            attribution_window_days_lag=days - 1,
            breakdowns=preset,
        )
        pipeline.run(source.with_resources("facebook_insights"))
        # the attribution window re-fetches the same days: still one row per breakdown value
        pipeline.run(source.with_resources("facebook_insights"))

    state = loaded_tables(pipeline)["facebook_insights"]
    assert set(values[0]) <= set(state.pk)
    with pipeline.sql_client() as client:
        loaded_days = client.execute_sql(
            "select count(distinct date_start) from "
            + client.make_qualified_table_name("facebook_insights")
        )[0][0]
    assert state.rows == loaded_days * len(values)
