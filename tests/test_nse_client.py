"""RED->GREEN integration tests for NseDisclosuresClient (100% MockTransport + tmp_path)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from catalyst_terminal.nse_client import (
    DiskResponseCache,
    NseDisclosuresClient,
    NseHttpSession,
)
from catalyst_terminal.nse_client.contracts import FilingRevisionType, FilingTaxonomy


def test_client_paginates_skips_governance_and_dedups_cached_xbrl(
    tmp_path: Path,
    nse_fixtures_dir: Path,
) -> None:
    coforge_xml = (nse_fixtures_dir / "coforge_q2fy27.xml").read_bytes()
    fin_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_INDAS_1_WEB.xml"
    gov_url = (
        "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_GOVERNANCE_2_WEB.xml"
    )
    requested_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        requested_urls.append(url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        if "/api/integrated-filing-results" in url:
            if "page=1" in url:
                return httpx.Response(
                    200,
                    json={
                        "size": 50,
                        "page": 1,
                        "totalCount": 2,
                        "data": [
                            {
                                "seq_Id": "1001",
                                "symbol": "COFORGE",
                                "cmName": "Coforge Limited",
                                "type": "Integrated Filing- Financials",
                                "type_Sub": "Original",
                                "consolidated": "Consolidated",
                                "qe_Date": "30-SEP-2026",
                                "audited": "Un-Audited",
                                "broadcast_Date": "23-Oct-2026 21:31:28",
                                "revised_Date": None,
                                "creation_Date": "23-Oct-2026 21:33:07",
                                "xbrl": fin_url,
                                "pdf_attach": "https://nsearchives.nseindia.in/corporate/null",
                            },
                            {
                                "seq_Id": "1002",
                                "symbol": "COFORGE",
                                "cmName": "Coforge Limited",
                                "type": "Integrated Filing- Governance",
                                "type_Sub": "New",
                                "consolidated": None,
                                "qe_Date": "30-SEP-2026",
                                "audited": None,
                                "broadcast_Date": "21-Oct-2026 22:58:53",
                                "revised_Date": None,
                                "creation_Date": "21-Oct-2026 22:58:53",
                                "xbrl": gov_url,
                                "pdf_attach": None,
                            },
                        ],
                    },
                )
            return httpx.Response(200, json={"size": 50, "page": 2, "totalCount": 2, "data": []})
        if url == fin_url or url == gov_url:
            return httpx.Response(200, content=coforge_xml)
        return httpx.Response(404, text="not found")

    cache = DiskResponseCache(root=tmp_path / "cache")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=cache,
        )
        first = client.fetch_integrated_filings("coforge")
        assert len(first.filings) == 2
        assert len(first.parsed_xbrl_by_seq_id) == 1
        assert "1001" in first.parsed_xbrl_by_seq_id
        assert first.parsed_xbrl_by_seq_id["1001"].taxonomy == FilingTaxonomy.INDAS
        assert gov_url not in requested_urls

        # Second call skips re-downloading cached seq_id 1001 XML
        second = client.fetch_integrated_filings("COFORGE", force_refresh=True)
        assert requested_urls.count(fin_url) == 1
        assert "1001" in second.parsed_xbrl_by_seq_id

        # Opt-in governance flag downloads gov_url
        with_gov = client.fetch_integrated_filings(
            "COFORGE",
            include_governance=True,
            force_refresh=True,
        )
        assert gov_url in requested_urls
        assert "1002" in with_gov.parsed_xbrl_by_seq_id


def test_client_handles_zero_total_count_and_multi_page_plus_legacy(
    tmp_path: Path,
    nse_fixtures_dir: Path,
) -> None:
    legacy_raw = (nse_fixtures_dir / "legacy_fin_results_coforge.json").read_text(encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        if "symbol=EMPTY" in url:
            return httpx.Response(200, json={"size": 50, "page": 1, "totalCount": 0, "data": []})
        if "/api/integrated-filing-results" in url and "page=1" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 1,
                    "totalCount": 2,
                    "data": [
                        {
                            "seq_Id": "p1",
                            "symbol": "MULTI",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:31:28",
                            "xbrl": None,
                        }
                    ],
                },
            )
        if "/api/integrated-filing-results" in url and "page=2" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 2,
                    "totalCount": 2,
                    "data": [
                        {
                            "seq_Id": "p2",
                            "symbol": "MULTI",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Revision",
                            "consolidated": "Consolidated",
                            "broadcast_Date": None,
                            "revised_Date": "03-NOV-2026 16:05:30",
                            "xbrl": None,
                        }
                    ],
                },
            )
        if "/api/corporates-financial-results" in url:
            return httpx.Response(200, text=legacy_raw)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        empty = client.fetch_integrated_filings("EMPTY")
        assert empty.filings == ()
        assert empty.truncated is False

        multi = client.fetch_integrated_filings("MULTI", include_legacy=True, download_xbrl=False)
        assert len(multi.filings) == 2
        assert multi.filings[1].revision_type == FilingRevisionType.REVISION
        assert len(multi.legacy_filings) == 4  # 2 quarterly + 2 annual from same fixture
        assert multi.dropped_legacy_count == 2  # 1 null broadCastDate per period


def test_client_fetches_index_csv_and_bulk_pledge_and_board_meetings(
    tmp_path: Path,
    nse_fixtures_dir: Path,
) -> None:
    bm_text = (nse_fixtures_dir / "board_meetings_coforge.json").read_text(encoding="utf-8")
    pledge_text = (nse_fixtures_dir / "pledge_data_coforge.json").read_text(encoding="utf-8")
    csv_text = (
        "Company Name,Industry,Symbol,Series,ISIN Code\n"
        "Coforge Ltd.,Information Technology,COFORGE,EQ,INE591G01025\n"
    )
    quote_text = (nse_fixtures_dir / "nextapi_quote_coforge.json").read_text(encoding="utf-8")
    pit_text = (nse_fixtures_dir / "pit_insider_coforge.json").read_text(encoding="utf-8")
    sast_text = (nse_fixtures_dir / "sast_reg29_coforge.json").read_text(encoding="utf-8")
    shp_text = (nse_fixtures_dir / "shareholding_coforge.json").read_text(encoding="utf-8")
    ann_text = (nse_fixtures_dir / "corp_announcements_coforge.json").read_text(encoding="utf-8")
    cal_text = (nse_fixtures_dir / "event_calendar_sample.json").read_text(encoding="utf-8")
    status_text = (nse_fixtures_dir / "nextapi_financial_status_coforge.json").read_text(
        encoding="utf-8"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/") or req.url.path.startswith(
            "/get-quotes/"
        ):
            return httpx.Response(200, text="<html>ok</html>")
        if "ind_niftymidcap150list.csv" in url:
            return httpx.Response(200, text=csv_text)
        if "corporate-pledgedata" in url:
            return httpx.Response(200, text=pledge_text)
        if "corporate-board-meetings" in url:
            return httpx.Response(200, text=bm_text)
        if "functionName=getSymbolData" in url:
            return httpx.Response(200, text=quote_text)
        if "functionName=getFinancialStatus" in url:
            return httpx.Response(200, text=status_text)
        if "corporate-announcements" in url:
            return httpx.Response(200, text=ann_text)
        if "event-calendar" in url:
            return httpx.Response(200, text=cal_text)
        if "corporate-share-holdings-master" in url:
            return httpx.Response(200, text=shp_text)
        if "corporate-sast-reg29" in url:
            return httpx.Response(200, text=sast_text)
        if "corporates-pit" in url:
            return httpx.Response(200, text=pit_text)
        if "corporates-corporateActions" in url:
            return httpx.Response(200, text=json.dumps([]))
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        assert len(client.fetch_index_constituents("midcap150")) == 1
        assert len(client.fetch_pledge_data()) == 1
        assert len(client.fetch_board_meetings("COFORGE")) == 3
        assert client.fetch_quote_metadata("COFORGE").isin == "INE591G01025"
        assert len(client.fetch_financial_status("COFORGE")) == 5
        assert len(client.fetch_announcements("COFORGE")) == 3
        assert len(client.fetch_event_calendar()) == 3
        assert len(client.fetch_shareholding_master("COFORGE")) == 2
        assert len(client.fetch_sast_reg29("COFORGE")) == 2
        assert len(client.fetch_pit_insider("COFORGE")) == 2
        assert client.fetch_corporate_actions("COFORGE") == ()
        with pytest.raises(ValueError, match="Unknown NSE index"):
            client.fetch_index_constituents("invalid_idx")
        pledge_single = client.fetch_pledge_data("COFORGE")
        assert pledge_single[0].perc_total_shares_pledged == pytest.approx(3.54)


def test_client_pagination_truncation_warning_and_json_cache_hit(tmp_path: Path) -> None:
    hits = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        hits[0] += 1
        if "event-calendar" in url:
            return httpx.Response(200, json=[])
        return httpx.Response(
            200,
            json={
                "size": 1,
                "page": 1,
                "totalCount": 5,
                "data": [
                    {
                        "seq_Id": f"s{hits[0]}",
                        "symbol": "CAP",
                        "type": "Integrated Filing- Financials",
                        "type_Sub": "Original",
                        "consolidated": "Consolidated",
                        "broadcast_Date": "23-Oct-2026 21:31:28",
                        "xbrl": None,
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
            page_size=1,
            max_pages=2,
        )
        batch = client.fetch_integrated_filings("CAP", download_xbrl=False)
        assert batch.truncated is True
        assert len(batch.warnings) == 1
        assert client.fetch_event_calendar() == ()
        before = hits[0]
        assert client.fetch_event_calendar() == ()
        assert hits[0] == before


def test_client_skip_xbrl_seq_ids_avoids_download_and_parse(tmp_path: Path) -> None:
    xbrl_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_INDAS_9_WEB.xml"
    fetched: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        fetched.append(url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        if "/api/integrated-filing-results" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 1,
                    "totalCount": 1,
                    "data": [
                        {
                            "seq_Id": "SKIP1",
                            "symbol": "SKIPCO",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:31:28",
                            "xbrl": xbrl_url,
                        }
                    ],
                },
            )
        return httpx.Response(500, text="should not be fetched")

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        batch = client.fetch_integrated_filings("SKIPCO", skip_xbrl_seq_ids={"SKIP1"})
        assert len(batch.filings) == 1
        assert batch.parsed_xbrl_by_seq_id == {}
        assert xbrl_url not in fetched


def test_client_isolates_malformed_and_timed_out_xbrl_per_filing(
    tmp_path: Path,
    nse_fixtures_dir: Path,
) -> None:
    good_xml = (nse_fixtures_dir / "coforge_q2fy27.xml").read_bytes()
    bad_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_BAD_1_WEB.xml"
    timeout_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_TO_2_WEB.xml"
    good_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_FILING_GOOD_3_WEB.xml"

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        if "/api/integrated-filing-results" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": 1,
                    "totalCount": 3,
                    "data": [
                        {
                            "seq_Id": "BAD1",
                            "symbol": "MIXCO",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:31:28",
                            "xbrl": bad_url,
                        },
                        {
                            "seq_Id": "TO2",
                            "symbol": "MIXCO",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:32:28",
                            "xbrl": timeout_url,
                        },
                        {
                            "seq_Id": "GOOD3",
                            "symbol": "MIXCO",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:33:28",
                            "xbrl": good_url,
                        },
                    ],
                },
            )
        if url == bad_url:
            return httpx.Response(200, content=b"<xbrl><unclosed")
        if url == timeout_url:
            raise httpx.ReadTimeout("timed out", request=req)
        if url == good_url:
            return httpx.Response(200, content=good_xml)
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(
                http_client=http_client,
                min_request_interval_seconds=0.0,
                max_retries=0,
            ),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        batch = client.fetch_integrated_filings("MIXCO")
        assert len(batch.filings) == 3
        assert list(batch.parsed_xbrl_by_seq_id.keys()) == ["GOOD3"]
        assert any("xbrl(BAD1): ExternalPayloadError" in w for w in batch.warnings)
        assert any("xbrl(TO2): NseFetchError" in w for w in batch.warnings)


def test_client_does_not_cache_http_200_html_error_page(tmp_path: Path) -> None:
    from catalyst_terminal.nse_client.contracts import ExternalPayloadError

    attempts = [0]

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        attempts[0] += 1
        if attempts[0] == 1:
            return httpx.Response(200, text="<html>Akamai Access Denied</html>")
        return httpx.Response(200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
        )
        with pytest.raises(ExternalPayloadError):
            client.fetch_event_calendar()
        assert client.fetch_event_calendar() == ()
        assert attempts[0] == 2


def test_client_deduplicates_integrated_pages_and_isolates_validation_error(
    tmp_path: Path,
) -> None:
    bad_redir_url = "https://nsearchives.nseindia.in/corporate/xbrl/INTEGRATED_REDIR_1_WEB.xml"

    def handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if req.url.path.startswith("/companies-listing/"):
            return httpx.Response(200, text="<html>ok</html>")
        if "/api/integrated-filing-results" in url:
            return httpx.Response(
                200,
                json={
                    "size": 50,
                    "page": -1,
                    "totalCount": 2,
                    "data": [
                        {
                            "seq_Id": "DUP1",
                            "symbol": "DUPCO",
                            "type": "Integrated Filing- Financials",
                            "type_Sub": "Original",
                            "consolidated": "Consolidated",
                            "broadcast_Date": "23-Oct-2026 21:31:28",
                            "xbrl": bad_redir_url,
                        }
                    ],
                },
            )
        if url == bad_redir_url:
            return httpx.Response(302, headers={"Location": "https://evil.example.com/x.xml"})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = NseDisclosuresClient(
            session=NseHttpSession(http_client=http_client, min_request_interval_seconds=0.0),
            cache=DiskResponseCache(root=tmp_path / "cache"),
            max_pages=5,
        )
        batch = client.fetch_integrated_filings("DUPCO")
        assert len(batch.filings) == 1
        assert batch.parsed_xbrl_by_seq_id == {}
        assert any("xbrl(DUP1): NseValidationError" in w for w in batch.warnings)
