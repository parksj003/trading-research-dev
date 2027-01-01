"""Regressions for real 2026-11-19 yfinance failures (12 metadata / 4 OHLC).

The working direct curl_cffi Yahoo collector must remain reachable after a
failed opportunistic yfinance stage. Adjusted prices need independently
attested native listing metadata, never guessed Yahoo ticker mappings.
"""
from datetime import datetime, timezone

import pandas as pd
import pytest

from test_manual_eod_yfinance import CUT, DummyYF, foreign, metadata, prices
from watchlist.manual_catalog import csv_bytes
from watchlist.manual_eod_contract import digest
from watchlist.manual_eod_provider import BASIS as RAW_BASIS
from watchlist.manual_eod_provider import RateLimited, Unavailable, specification
from watchlist.manual_eod_publish import build_snapshot
from watchlist.manual_eod_yfinance import BASIS as YF_BASIS, YFinanceBatch, _verified_identity


class NoMetadata(DummyYF):
    def ticker(self, symbol):
        class Ticker:
            def get_history_metadata(self):
                # Reproduces the missing/incomplete metadata observed for
                # 12/16 operational batch candidates, without falsifying it.
                return {}
        return Ticker()


class BadCandles(DummyYF):
    def download(self, **kwargs):
        self.downloads.append(kwargs)
        frames=prices(kwargs['tickers'])
        column=(kwargs['tickers'][0], 'High')
        frames.loc[pd.Timestamp('2026-11-12'),column]=0
        return frames


class Direct:
    def __init__(self, fail=False):
        self.calls=0
        self.operations=[]
        self.request_log=[]
        self.fail=fail

    def fetch(self,spec,instant,**kwargs):
        self.calls+=1
        self.operations.append((spec['symbol'],kwargs))
        self.request_log.append(dict(market=spec['market'],symbol=spec['symbol'],
            operation='identity' if kwargs.get('metadata_only') else 'price',status=429 if self.fail else 200))
        if self.fail:
            raise RateLimited('PROVIDER_RATE_LIMITED')
        evidence=dict(provider_symbol=spec['candidates'][0],
            provider_exchange=spec['provider_exchanges'][0],currency=spec['currency'],
            instrument_type='ETF' if spec['asset_type']=='etf' else 'EQUITY',
            timezone=spec['provider_timezones'][0])
        if kwargs.get('metadata_only'):
            return [],evidence,0
        return [dict(d='2026-11-12',o=200.,h=210.,l=195.,c=205.,v=900.)],evidence,0


def snapshot(rows, provider, yf_batch=None, *, prior=None, cutoff=CUT, run='20261112T230000Z-one'):
    return build_snapshot(rows,catalog_sha256=digest(csv_bytes(rows)),
        core=dict(run_id=run,generated_at=cutoff.isoformat()),core_commit='a'*40,
        workflow_run_id='123',cutoff=cutoff,provider=provider,
        previous=prior,clock=lambda:cutoff,yf_batch=yf_batch)


@pytest.mark.parametrize('symbol,currency',[
    ('NYSE:JPM','USD'), ('TSE:9983','JPY'), ('HKEX:1299','HKD'),
    ('SSE:600859','CNY'), ('XETR:VOW','EUR'),
])
def test_unavailable_yfinance_metadata_recovers_using_direct_identity_only(symbol,currency):
    item=foreign(symbol,currency)
    spec=specification(item)
    fake=NoMetadata({spec['candidates'][0]:spec})
    yf=YFinanceBatch(fake.download,fake.ticker,max_symbols=1)
    provider=Direct()
    result=snapshot([item],provider,yf)
    entry=result['instruments'][symbol]
    assert provider.calls==1
    assert provider.operations==[(symbol,dict(metadata_only=True))]
    assert entry['status']=='current'
    assert entry['acquisition']=='yfinance_batch'
    assert entry['adjustment']==YF_BASIS
    assert entry['bars']['c']==[102.,103.]
    assert entry['source_symbol']==spec['candidates'][0]
    assert entry['listing_identity']['evidence']=='yahoo-chart-meta-v1'
    assert entry['yfinance_identity_source']=='direct_chart_metadata'
    assert result['collection_metrics']['yfinance_identity_assisted']==1
    assert result['collection_metrics']['yfinance_verified']==1
    assert result['collection_metrics']['yfinance_published']==1
    assert result['collection_metrics']['http_requests']==1
    assert yf.diagnostics()['identity_verified_by_direct']==1


def test_recent_previous_listing_identity_attests_yfinance_without_extra_http():
    item=foreign('NYSE:IBM','USD')
    initial=snapshot([item],Direct())
    assert initial['instruments'][item['symbol']]['adjustment']==RAW_BASIS
    later=datetime(2026,11,13,23,tzinfo=timezone.utc)
    spec=specification(item)
    yf=YFinanceBatch(NoMetadata({spec['candidates'][0]:spec}).download,
        NoMetadata({spec['candidates'][0]:spec}).ticker,max_symbols=1)
    direct=Direct(fail=True)
    result=snapshot([item],direct,yf,prior=initial,cutoff=later,run='20261113T230000Z-two')
    entry=result['instruments'][item['symbol']]
    assert direct.calls==0
    assert entry['adjustment']==YF_BASIS
    assert entry['bars']['c']==[102.,103.]
    assert entry['last_final_session']=='2026-11-12'
    assert entry['status']=='stale'
    assert entry['yfinance_identity_source']=='previous_snapshot'
    assert result['collection_metrics']['yfinance_identity_assisted']==1
    assert yf.diagnostics()['identity_verified_by_previous']==1


def test_invalid_yfinance_candle_falls_back_to_real_direct_ohlc_not_missing():
    item=foreign('SSE:601766','CNY')
    spec=specification(item)
    fake=BadCandles({spec['candidates'][0]:spec})
    yf=YFinanceBatch(fake.download,fake.ticker,max_symbols=1)
    direct=Direct()
    doc=snapshot([item],direct,yf)
    e=doc['instruments'][item['symbol']]
    assert e['status']=='current'
    assert e['acquisition']=='provider'
    assert e['adjustment']==RAW_BASIS
    assert e['bars']['c']==[205.]
    assert direct.operations==[(item['symbol'],{'start':None})]
    assert e['yfinance_failure_reason']=='YFINANCE_INVALID_OHLC'
    assert yf.diagnostics()['verified']==0


def test_yfinance_bad_ohlc_and_provider_rate_limit_retains_old_unmodified_prices():
    item=foreign('SSE:601766','CNY')
    old=snapshot([item],Direct())
    original=old['instruments'][item['symbol']]
    spec=specification(item)
    fake=BadCandles({spec['candidates'][0]:spec})
    later=datetime(2026,11,13,23,tzinfo=timezone.utc)
    doc=snapshot([item],Direct(fail=True),
        YFinanceBatch(fake.download,fake.ticker,max_symbols=1),
        prior=old,cutoff=later,run='20261113T230000Z-two')
    new=doc['instruments'][item['symbol']]
    assert new['status']=='retained'
    assert new['reason']=='PROVIDER_RATE_LIMITED'
    assert new['bars']==original['bars']
    assert new['adjustment']==RAW_BASIS
    assert new['last_success_at']==original['last_success_at']
    assert new['last_final_session']==original['last_final_session']
    assert new['yfinance_failure_reason']=='YFINANCE_INVALID_OHLC'


def test_explicit_yfinance_wrong_currency_cannot_be_attested_as_adjusted_prices():
    item=foreign('TSE:7203','JPY')
    spec=specification(item)
    broken=DummyYF({spec['candidates'][0]:spec},
        broken={spec['candidates'][0]:{'currency':'USD'}})
    direct=Direct()
    doc=snapshot([item],direct,YFinanceBatch(broken.download,broken.ticker,max_symbols=1))
    entry=doc['instruments'][item['symbol']]
    assert direct.calls==0
    assert entry['status']=='missing'
    assert entry['reason']=='YFINANCE_CURRENCY_MISMATCH'
    assert not entry['bars']


def test_missing_yfinance_metadata_fields_are_unavailable_not_identity_conflicts():
    spec=specification(foreign('HKEX:1299','HKD'))
    with pytest.raises(Unavailable,match='LISTING_METADATA_UNAVAILABLE'):
        _verified_identity(dict(symbol=spec['candidates'][0],currency='HKD'),spec)
    with pytest.raises(Unavailable,match='CURRENCY_MISMATCH'):
        _verified_identity({**metadata(spec),'currency':'USD'},spec)



def test_expired_adjusted_listing_can_refresh_under_raw_backlog():
    """A staged adjusted series must get a chance to renew its identity."""
    adjusted = foreign('NYSE:ADJ', 'USD')
    raw = [foreign(f'NYSE:RAW{i}', 'USD') for i in range(16)]
    rows = raw + [adjusted]
    spec = specification(adjusted)
    fake = NoMetadata({spec['candidates'][0]: spec})
    first = snapshot([adjusted], Direct(), YFinanceBatch(fake.download, fake.ticker, max_symbols=1))
    prior = snapshot(rows, Direct(), prior=first, run='20261112T230001Z-added')
    for item in prior['instruments'].values():
        item.update(status='retained', reason='PROVIDER_REQUEST_BUDGET_DEFERRED',
                    expected_session='2026-11-13')
    later = datetime(2026, 11, 24, 23, tzinfo=timezone.utc)
    def download(**kw):
        frame = prices(kw['tickers'])
        frame.loc[pd.Timestamp('2026-11-24')] = frame.iloc[-1]
        return frame
    direct = Direct()
    result = build_snapshot(rows, catalog_sha256=digest(csv_bytes(rows)),
        core=dict(run_id='20261124T230000Z-next', generated_at=later.isoformat()),
        core_commit='b'*40, workflow_run_id='456', cutoff=later, provider=direct,
        previous=prior, clock=lambda:later, max_provider_requests=8,
        yf_batch=YFinanceBatch(download, fake.ticker, max_symbols=1))
    entry = result['instruments'][adjusted['symbol']]
    assert entry['status'] == 'current'
    assert entry['adjustment'] == YF_BASIS
    assert entry['last_final_session'] == '2026-11-24'
    assert direct.operations.count(('NYSE:ADJ', {'metadata_only': True})) == 1
    assert direct.calls == 8
    assert result['catalog_order'] == [r['symbol'] for r in rows]


@pytest.mark.parametrize('reserved,expected', [(0, 0), (3, 0), (8, 2), (16, 4), (64, 4)])
def test_listing_renewals_only_prioritize_eligible_adjusted_advances(reserved, expected):
    from watchlist.manual_eod_cache import attest_identity
    from watchlist.manual_eod_publish import _renewal_priority

    rows = [foreign(f'NYSE:S{i}', 'USD') for i in range(12)]
    symbols = [row['symbol'] for row in rows]
    prior = {s: dict(adjustment=YF_BASIS, reason='YFINANCE_REFRESH_DEFERRED',
                     last_final_session='2026-11-11') for s in symbols}
    staged = {s: dict(rows=[dict(d='2026-11-12')],
                      reason='YFINANCE_LISTING_METADATA_UNAVAILABLE') for s in symbols}
    spec = specification(rows[0])
    _, identity, _ = Direct().fetch(spec, CUT, metadata_only=True)
    prior[symbols[0]]['listing_identity'] = attest_identity(spec, identity, CUT)
    prior[symbols[1]]['adjustment'] = RAW_BASIS
    staged[symbols[2]]['reason'] = 'YFINANCE_EXCHANGE_MISMATCH'
    staged[symbols[3]]['rows'] = []
    staged[symbols[4]]['rows'][0]['d'] = '2026-11-11'
    prior[symbols[5]]['reason'] = 'INVALID_REAL_OHLC'
    assert _renewal_priority(rows, prior, staged, CUT, reserved) == set(symbols[6:6+expected])


def test_metadata_only_cache_shares_renewal_limit_without_bypassing_checks():
    from watchlist.manual_eod_cache import Inspection
    from watchlist.manual_eod_publish import _renewal_priority

    rows = [foreign(f'NYSE:S{i}', 'USD') for i in range(10)]
    symbols = [row['symbol'] for row in rows]
    prior = {s: dict(adjustment=YF_BASIS, reason='PROVIDER_REQUEST_BUDGET_DEFERRED',
                     last_final_session='2026-11-11') for s in symbols}
    staged = {s: dict(metadata_only=True, rows=None,
                      reason='YFINANCE_LISTING_METADATA_UNAVAILABLE') for s in symbols}
    cache = {s: Inspection('CACHE_IDENTITY_UNVERIFIED', 'identity_pending',
                           checks={'fresh': True}, rows=[dict(d='2026-11-12')],
                           basis=YF_BASIS) for s in symbols}
    del cache[symbols[0]]
    cache[symbols[1]].classification = 'stale'
    cache[symbols[2]].basis = RAW_BASIS
    cache[symbols[3]].rows = []
    cache[symbols[4]].rows[0]['d'] = '2026-11-11'
    staged[symbols[5]]['reason'] = 'YFINANCE_EXCHANGE_MISMATCH'
    staged[symbols[6]].update(metadata_only=False, rows=[dict(d='2026-11-12')])
    prior[symbols[-1]]['last_final_session'] = '2026-11-02'
    assert _renewal_priority(rows, prior, staged, CUT, 8, cache) == {symbols[6], symbols[9]}
    assert _renewal_priority(rows, prior, staged, CUT, 16, cache) == set(symbols[6:])
    assert _renewal_priority(rows, prior, staged, CUT, 0, cache) == set()
