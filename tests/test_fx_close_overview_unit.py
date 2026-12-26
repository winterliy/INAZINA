from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from web_api import server

CHAIN = 'managers.accounting_journal.AccountingJournal.wallet_balance_chain'
CLEAN_CHAIN = {'balance_chain_gaps': 0, 'balance_chain_baselined_rows': 0}


def test_overview_marks_stale_fx_run_as_not_ready():
    conn = SimpleNamespace(execute=lambda *args: [])
    domain = SimpleNamespace(db=SimpleNamespace(readonly=lambda: nullcontext(conn)))
    stale = {'period': '2026-01-01', 'status': 'mismatch',
             'findings': [{'currency': 'USD', 'status': 'stale_or_invalid_run'}]}
    with patch.object(server, 'domain', return_value=domain), patch(CHAIN, return_value=CLEAN_CHAIN), \
         patch('managers.fx_residual.FxResiduals.report', return_value=[]), \
         patch('managers.fx_residual.FxResiduals.history', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.collect', return_value={}), \
         patch('managers.fx_revaluation.FxRevaluation.preview', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.history', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.close_check', return_value=stale):
        result = server.accounting_close_overview()
    gate = next(item for item in result['gates'] if item['key'] == 'fx_revaluation')
    assert gate['ok'] is False
    assert result['revaluation']['closeCheck'] == stale


def test_overview_blocks_close_on_a_mutable_baseline():
    conn = SimpleNamespace(execute=lambda *args: [])
    domain = SimpleNamespace(db=SimpleNamespace(readonly=lambda: nullcontext(conn)))
    clean = {'period': '2026-01-01', 'status': 'matched', 'findings': []}
    with patch.object(server, 'domain', return_value=domain), patch(CHAIN, return_value=CLEAN_CHAIN), \
         patch('managers.fx_residual.FxResiduals.report', return_value=[]), \
         patch('managers.fx_residual.FxResiduals.history', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.collect', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.immutability_findings',
               return_value=[{'table': 'x_baseline', 'status': 'mutable_baseline'}]), \
         patch('managers.fx_revaluation.FxRevaluation.preview', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.history', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.corrections', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.close_check', return_value=clean):
        result = server.accounting_close_overview()
    gate = next(item for item in result['gates'] if item['key'] == 'baseline_immutable')
    assert gate['ok'] is False


def test_overview_exposes_amount_tables_not_traced_to_the_ledger():
    conn = SimpleNamespace(execute=lambda *args: [])
    domain = SimpleNamespace(db=SimpleNamespace(readonly=lambda: nullcontext(conn)))
    clean = {'period': '2026-01-01', 'status': 'matched', 'findings': []}
    report = {'status': 'matched', 'findings': [], 'close_ready': False, 'amount_field_coverage': {'status': 'matched', 'unclassified': []},
              'consumer_coverage': {'unconnected': [{'source_table': 'loan_fees'}]}}
    with patch.object(server, 'domain', return_value=domain), patch(CHAIN, return_value=CLEAN_CHAIN), \
         patch('managers.fx_residual.FxResiduals.report', return_value=[]), \
         patch('managers.fx_residual.FxResiduals.history', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.collect', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.immutability_findings', return_value=[]), \
         patch('managers.accounting_journal.AccountingJournal.reconcile_all_financial_ledgers', return_value=report), \
         patch('managers.fx_revaluation.FxRevaluation.preview', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.history', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.corrections', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.close_check', return_value=clean):
        result = server.accounting_close_overview(check=True)
    gate = next(item for item in result['gates'] if item['key'] == 'lineage')
    assert gate['ok'] is False and '1' in gate['detail']
    assert result['closeReady'] is False


def test_overview_blocks_close_on_a_wallet_balance_gap():
    conn = SimpleNamespace(execute=lambda *args: [])
    domain = SimpleNamespace(db=SimpleNamespace(readonly=lambda: nullcontext(conn)))
    clean = {'period': '2026-01-01', 'status': 'matched', 'findings': []}
    report = {'status': 'matched', 'findings': [], 'close_ready': True, 'amount_field_coverage': {'status': 'matched'},
              'consumer_coverage': {'unconnected': []}}
    with patch.object(server, 'domain', return_value=domain), \
         patch(CHAIN, return_value={'balance_chain_gaps': 1, 'balance_chain_baselined_rows': 399}), \
         patch('managers.fx_residual.FxResiduals.report', return_value=[]), \
         patch('managers.fx_residual.FxResiduals.history', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.collect', return_value=[]), \
         patch('managers.baseline_report.BaselineReport.immutability_findings', return_value=[]), \
         patch('managers.accounting_journal.AccountingJournal.reconcile_all_financial_ledgers', return_value=report), \
         patch('managers.fx_revaluation.FxRevaluation.preview', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.history', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.corrections', return_value=[]), \
         patch('managers.fx_revaluation.FxRevaluation.close_check', return_value=clean):
        result = server.accounting_close_overview(check=True)
    gate = next(item for item in result['gates'] if item['key'] == 'wallet_balance_chain')
    assert gate['ok'] is False and gate['detail'] == '어긋남 1건 · 기준선 이전 399건'
    assert result['closeReady'] is False
