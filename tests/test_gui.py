"""Walk the real Qt controls with invented HTTP data and observe saved files."""
import zipfile

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton

from ops_metric_harvest.gui import main_window as main_window_module
from ops_metric_harvest.gui.main_window import MainWindow
from ops_metric_harvest.oie_fixtures import EPOCH_MS
from tests.fixtures.oie_http import serve_fixture


def wait_idle(qtbot, window):
    qtbot.waitUntil(lambda: not window.jobs, timeout=15000)


def login(qtbot, window, url):
    window.server_edit.setText(url)
    qtbot.mouseClick(window.sources_button, Qt.LeftButton)
    wait_idle(qtbot, window)
    assert window.source_combo.count() == 2
    window.user_edit.setText('harbor-operator')
    window.password_edit.setText('invented-password')
    qtbot.mouseClick(window.login_button, Qt.LeftButton)
    wait_idle(qtbot, window)
    assert window.session and window.session.state == 'open'
    assert window.password_edit.text() == ''


def select_ledger(qtbot, window):
    window.search_edit.setText('ledger-db-01')
    qtbot.mouseClick(window.search_button, Qt.LeftButton)
    wait_idle(qtbot, window)
    assert window.objects_table.rowCount() >= 2
    row = next(i for i, obj in enumerate(window.search_rows) if obj['resourceKey']['resourceKindKey'] == 'VirtualMachine')
    window.objects_table.selectRow(row)
    wait_idle(qtbot, window)
    qtbot.mouseClick(window.fields_button, Qt.LeftButton)
    wait_idle(qtbot, window)
    assert window.metrics and window.props


@pytest.fixture
def window(qtbot):
    win = MainWindow(clock=lambda: EPOCH_MS/1000)
    win.show()
    yield win
    if win.session and win.session.client:
        win.session.client.retries = 1
        win.session.client.timeout = 1
    win.logout()
    wait_idle(qtbot, win)
    win.close()


def test_signin_to_property_only_export(qtbot, window, tmp_path):
    with serve_fixture() as (url, fixture, calls, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        window.field_tabs.setCurrentIndex(1)
        row = next(i for i, p in enumerate(window.props) if p['key'] == 'summary|guest|fullName')
        window.property_table.selectRow(row)
        window.property_table.item(row, 0).setCheckState(Qt.Checked)
        assert 'Timestamp (UTC)' in window.preview_value.text()
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        assert 'no history query' in window.range_reason.text()
        window.output_edit.setText(str(tmp_path))
        window.stem_edit.setText('property-only')
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert fixture.history_calls == 0
        with zipfile.ZipFile(window.result.path) as archive:
            assert 'properties.csv' in archive.namelist()
            assert 'metrics.csv' not in archive.namelist()
        assert calls.count(('POST', '/auth/token/acquire')) == 1
        window.logout()
        wait_idle(qtbot, window)
        assert ('POST', '/auth/token/release') in calls


def test_preview_then_metric_export(qtbot, window, tmp_path):
    with serve_fixture() as (url, fixture, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'cpu|usage_average')
        window.metric_table.selectRow(row)
        qtbot.mouseClick(window.preview_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.preview_table.rowCount() == 72
        assert fixture.history_calls == 1
        window.metric_table.item(row, 0).setCheckState(Qt.Checked)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        assert 'Samples, estimate  ~288' in window.estimate_text.text()
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert window.result.files['metrics.csv']['rows'] == 288
        window.logout()
        wait_idle(qtbot, window)


def test_search_cancel_keeps_navigation_and_selection(qtbot, window):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        window.navigate(0)
        before = window.selected['identifier']
        control['delay'] = .1
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        assert window.nav[1].isEnabled()
        assert window.fields_button.isEnabled()
        qtbot.mouseClick(window.search_bar.cancel, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.selected['identifier'] == before
        assert window.search_bar.message.text() == 'Query cancelled.'
        window.logout()
        wait_idle(qtbot, window)


def test_failure_offers_retry_with_object_and_reason(qtbot, window):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        control['failure'] = ('/resources/stats/query', 503, 'Service Unavailable')
        window.session.client.retries = 1
        window.metric_table.selectRow(0)
        qtbot.mouseClick(window.preview_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert 'ledger-db-01' in window.preview_bar.message.text()
        assert 'HTTP 503' in window.preview_bar.message.text()
        assert window.preview_bar.retry.isVisible()
        control['failure'] = None
        qtbot.mouseClick(window.preview_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.preview_table.rowCount() == 72
        window.logout()
        wait_idle(qtbot, window)


def test_selection_change_drops_stale_fields(qtbot, window):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        control['delay'] = .05
        window.load_fields()
        window.clear_selection()
        wait_idle(qtbot, window)
        assert window.selected is None and not window.metrics and not window.props
        assert window.metric_table.rowCount() == 0
        window.logout()
        wait_idle(qtbot, window)


def test_instance_change_discards_previous_preview(qtbot, window):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'cpu:*|usage_average')
        window.metric_table.selectRow(row)
        control['delay'] = .1
        qtbot.mouseClick(window.preview_button, Qt.LeftButton)
        window.instance_combo.setCurrentIndex(1)
        wait_idle(qtbot, window)
        assert window.preview_table.rowCount() == 0
        assert window.preview_value.text() == ''
        qtbot.mouseClick(window.preview_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.preview_table.rowCount() == 72
        window.logout()
        wait_idle(qtbot, window)


def test_cancel_login_releases_acquired_token(qtbot, window):
    with serve_fixture(delay=.05) as (url, _, calls, _):
        window.server_edit.setText(url)
        qtbot.mouseClick(window.sources_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        window.user_edit.setText('harbor-operator')
        window.password_edit.setText('invented-password')
        qtbot.mouseClick(window.login_button, Qt.LeftButton)
        qtbot.waitUntil(lambda: ('GET', '/versions/current') in calls, timeout=5000)
        qtbot.mouseClick(window.login_bar.cancel, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.session is None
        assert ('POST', '/auth/token/release') in calls


def test_partial_export_retry_uses_reviewed_object(qtbot, window, tmp_path):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'cpu|usage_average')
        window.metric_table.item(row, 0).setCheckState(Qt.Checked)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        window.session.client.retries = 1
        control['failure'] = ('/resources/stats/query', 503, 'Service Unavailable')
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        partial = window.result.path
        assert window.result.status == 'PARTIAL'
        control['failure'] = None
        window.clear_selection()
        qtbot.mouseClick(window.export_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert window.result.path != partial
        assert window.result.files['metrics.csv']['rows'] == 288
        with zipfile.ZipFile(partial) as archive:
            assert b'PARTIAL' in archive.comment
        window.logout()
        wait_idle(qtbot, window)


def pick_cpu(window):
    row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'cpu|usage_average')
    window.metric_table.item(row, 0).setCheckState(Qt.Checked)


def test_preset_range_follows_clock_on_plan_open_and_export(qtbot, tmp_path, monkeypatch):
    now = [EPOCH_MS / 1000]
    win = MainWindow(clock=lambda: now[0])
    win.show()
    plans = []
    real = main_window_module.export_object
    monkeypatch.setattr(main_window_module, 'export_object',
                        lambda client, plan, *args: plans.append(plan) or real(client, plan, *args))
    with serve_fixture() as (url, _, _, _):
        login(qtbot, win, url)
        select_ledger(qtbot, win)
        pick_cpu(win)
        win.navigate(2)
        assert win.to_edit.dateTime().toMSecsSinceEpoch() == EPOCH_MS
        now[0] += 3 * 3600
        win.navigate(1)
        win.navigate(2)
        assert win.to_edit.dateTime().toMSecsSinceEpoch() == EPOCH_MS + 3 * 3600 * 1000
        now[0] += 3 * 3600
        win.output_edit.setText(str(tmp_path))
        qtbot.mouseClick(win.export_button, Qt.LeftButton)
        wait_idle(qtbot, win)
        assert (plans[0].begin, plans[0].end) == (EPOCH_MS + 6 * 3600 * 1000 - 86400000, EPOCH_MS + 6 * 3600 * 1000)
        win.logout()
        wait_idle(qtbot, win)
        win.close()


def test_403_on_inventory_shows_the_session_state(qtbot, window):
    with serve_fixture() as (url, _, _, control):
        control['failure'] = ('/resources', 403, 'Forbidden')
        login(qtbot, window, url)
        assert window.forbidden_card.isVisible()
        assert window.forbidden_banner.text() == 'GET /suite-api/api/resources: 403 Forbidden · harbor-operator (Local Users)'
        assert window.session_button.text().startswith('403 Forbidden · harbor-operator')
        assert window.session_button.property('status') == 'warn'
        assert 'Token and version succeeded' in window.forbidden_details.text()
        buttons = {b.text(): b for b in window.forbidden_card.findChildren(QPushButton)}
        assert {'Retry', 'Copy details', 'Log out'} <= set(buttons)
        buttons['Copy details'].click()
        assert 'GET /suite-api/api/resources: 403 Forbidden' in QApplication.clipboard().text()
        assert 'invented-password' not in QApplication.clipboard().text()
        buttons['Retry'].click()
        wait_idle(qtbot, window)
        assert window.forbidden_card.isVisible() and 'HTTP 403' in window.forbidden_bar.message.text()
        control['failure'] = None
        buttons['Retry'].click()
        wait_idle(qtbot, window)
        assert not window.forbidden_card.isVisible() and window.forbidden is None
        assert window.session_button.text().startswith('Connected')
        assert window.session_button.property('status') == ''
        assert window.pages.currentIndex() == 1 and window.kind_filter.count() > 1
        control['failure'] = ('/resources', 403, 'Forbidden')
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.forbidden_card.isVisible()
        buttons['Log out'].click()
        wait_idle(qtbot, window)
        assert window.session is None and window.forbidden is None and window.login_card.isVisible()


def test_duplicate_names_show_adapter_instance_and_path(qtbot, window):
    with serve_fixture() as (url, _, _, _):
        login(qtbot, window, url)
        window.search_edit.setText('ledger-db-01')
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.objects_table.horizontalHeaderItem(2).text() == 'Adapter instance › path'
        cells = [window.objects_table.item(r, 2).text() for r in range(window.objects_table.rowCount())]
        assert all(' › ' in cell for cell in cells)
        assert {cell.split(' › ')[0] for cell in cells} == {'vc-harbor-01', 'sa-harbor-01'}
        window.search_edit.setText('esx-prod')
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert all(' › ' not in window.objects_table.item(r, 2).text() for r in range(window.objects_table.rowCount()))
        window.logout()
        wait_idle(qtbot, window)


def test_plan_estimates_duration_from_measured_requests(qtbot, window):
    with serve_fixture(delay=.02) as (url, _, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        assert 'Duration  ~1 s' in window.estimate_text.text()
        window.logout()
        wait_idle(qtbot, window)


def test_expired_session_export_is_partial_and_says_why(qtbot, window, tmp_path):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        control['failure'] = ('/resources/stats/query', 401, 'Unauthorized')
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'PARTIAL' and window.result.path.endswith('-PARTIAL.zip')
        assert window.result_title.text() == 'Export partial · session expired'
        assert window.session.state == 'expired'
        window.logout()
        wait_idle(qtbot, window)


def test_failed_export_does_not_claim_to_be_running(qtbot, window, tmp_path):
    with serve_fixture() as (url, _, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        window.stem_edit.setText('again')
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result_title.text() == 'Export complete'
        window.back_to_plan()
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result_title.text() == 'Export failed'
        assert window.output_result.text() == ''
        assert 'exists' in window.export_bar.message.text()
        window.logout()
        wait_idle(qtbot, window)


def test_metric_without_samples_is_tagged_no_data_six_hours(qtbot, window):
    with serve_fixture() as (url, _, _, _):
        login(qtbot, window, url)
        window.search_edit.setText('web-04')
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        window.objects_table.selectRow(0)
        qtbot.mouseClick(window.fields_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'disk|requests')
        assert window.metric_table.item(row, 5).text() == 'No data · 6 h'
        window.logout()
        wait_idle(qtbot, window)


@pytest.mark.parametrize('status,reason', [(403, 'Forbidden'), (404, 'Not Found')])
def test_adapter_lookup_failure_keeps_kind_filters_and_retries_alone(qtbot, window, status, reason):
    with serve_fixture() as (url, _, calls, control):
        control['failure'] = ('/adapters', status, reason)
        login(qtbot, window, url)
        assert window.kind_filter.count() > 1
        assert window.source_filter.count() == 1
        assert 'Adapter instance query' in window.source_filter_bar.message.text()
        assert f'HTTP {status} on GET /adapters' in window.source_filter_bar.message.text()
        assert window.source_filter_bar.retry.isVisible()
        index = window.kind_filter.findData('VirtualMachine')
        assert index > 0
        window.kind_filter.setCurrentIndex(index)
        window.search_edit.setText('ledger-db-01')
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.search_rows
        assert all(o['resourceKey']['resourceKindKey'] == 'VirtualMachine' for o in window.search_rows)
        before = len(calls)
        control['failure'] = None
        qtbot.mouseClick(window.source_filter_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert calls[before:] == [('GET', '/adapters')]
        assert window.source_filter.count() > 1
        assert window.kind_filter.currentData() == 'VirtualMachine'
        assert not window.source_filter_bar.isVisible()
        window.logout()
        wait_idle(qtbot, window)


@pytest.mark.parametrize('endpoint', ['catalogue', 'object', 'latest'])
def test_property_denial_keeps_metrics_available_and_retry_recovers(qtbot, window, tmp_path, endpoint):
    with serve_fixture() as (url, _, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        obj = window.selected
        rk = obj['resourceKey']
        paths = {
            'catalogue': f"/adapterkinds/{rk['adapterKindKey']}/resourcekinds/{rk['resourceKindKey']}/properties",
            'object': f"/resources/{obj['identifier']}/properties",
            'latest': '/resources/properties/latest/query',
        }
        control['failure'] = (paths[endpoint], 403, 'Forbidden')
        window.load_fields()
        wait_idle(qtbot, window)
        assert window.metrics and not window.props
        assert window.metric_table.rowCount() > 0
        assert window.property_table.rowCount() == 0
        assert 'Property query · ledger-db-01' in window.properties_bar.message.text()
        assert 'HTTP 403' in window.properties_bar.message.text()
        assert window.properties_bar.retry.isVisible()
        pick_cpu(window)
        row = next(i for i, m in enumerate(window.metrics) if m['key'] == 'cpu|usage_average')
        window.metric_table.selectRow(row)
        qtbot.mouseClick(window.preview_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.preview_table.rowCount() == 72
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert window.result.files['metrics.csv']['rows'] == 288
        window.navigate(1)
        control['failure'] = None
        qtbot.mouseClick(window.properties_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.props and not window.properties_bar.isVisible()
        assert 'cpu|usage_average' in window.picked_metrics
        window.logout()
        wait_idle(qtbot, window)


def test_new_search_result_at_same_row_selects_the_new_object(qtbot, window):
    with serve_fixture('large') as (url, _, _, _):
        login(qtbot, window, url)
        for name in ('ledger-db-01', 'esx-harbor-04'):
            window.search_edit.setText(name)
            qtbot.mouseClick(window.search_button, Qt.LeftButton)
            wait_idle(qtbot, window)
            rect = window.objects_table.visualItemRect(window.objects_table.item(0, 0))
            qtbot.mouseClick(window.objects_table.viewport(), Qt.LeftButton, pos=rect.center())
            wait_idle(qtbot, window)
            assert window.selected['resourceKey']['name'] == name
        qtbot.mouseClick(window.fields_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.metrics and not window.props
        assert 'esx-harbor-04' in window.properties_bar.message.text()
        assert 'HTTP 403' in window.properties_bar.message.text()
        window.logout()
        wait_idle(qtbot, window)


def test_removed_object_can_be_selected_again_from_one_result(qtbot, window):
    with serve_fixture() as (url, _, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        identifier = window.selected['identifier']
        window.navigate(0)
        window.search_edit.setText(identifier)
        qtbot.mouseClick(window.search_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.objects_table.rowCount() == 1
        rect = window.objects_table.visualItemRect(window.objects_table.item(0, 0))
        qtbot.mouseClick(window.objects_table.viewport(), Qt.LeftButton, pos=rect.center())
        wait_idle(qtbot, window)
        qtbot.mouseClick(window.clear_button, Qt.LeftButton)
        assert window.selected is None
        assert not window.objects_table.selectedItems()
        qtbot.mouseClick(window.objects_table.viewport(), Qt.LeftButton, pos=rect.center())
        wait_idle(qtbot, window)
        assert window.selected['identifier'] == identifier
        assert window.fields_button.isEnabled()
        window.logout()
        wait_idle(qtbot, window)


def test_session_ended_login_and_resume_keeps_original_range(qtbot, window, tmp_path):
    with serve_fixture() as (url, fixture, _, control):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        window.navigate(2)
        window.output_edit.setText(str(tmp_path))
        window.query_window_hours = 12
        control['failure'] = ('/resources/stats/query', 401, 'Unauthorized')
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        partial = window.result.path
        assert window.export_bar.retry.text() == 'Log in and resume · 1 pair'
        assert window.progress.value() == 0
        assert window.progress.format() == 'NOT FINISHED'
        # Change the clock: resuming must use the frozen range, not the preset.
        window.clock = lambda: (EPOCH_MS + 86400000) / 1000
        control['failure'] = None
        qtbot.mouseClick(window.export_bar.retry, Qt.LeftButton)
        assert window.pages.currentIndex() == 0
        window.password_edit.setText('invented-password')
        qtbot.mouseClick(window.login_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert window.result.files['metrics.csv']['rows'] == 288
        assert window.pages.currentIndex() == 3
        assert window.nav[2].isChecked()
        with zipfile.ZipFile(window.result.path) as archive:
            import csv
            import io
            data = list(csv.DictReader(io.StringIO(archive.read('metrics.csv').decode())))
            assert {r['pass'] for r in data} == {'2'}
        with zipfile.ZipFile(partial) as archive:
            assert b'PARTIAL' in archive.comment
        window.logout()
        wait_idle(qtbot, window)



def test_packaging_failure_retry_uses_saved_journal(qtbot, window, tmp_path, monkeypatch):
    from ops_metric_harvest.oie_export import ExportWriter
    finish = ExportWriter.finish
    def fail(*args, **kwargs):
        raise OSError('Output disk unavailable')
    with serve_fixture() as (url, fixture, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        window.stem_edit.setText('recover-failure')
        monkeypatch.setattr(ExportWriter, 'finish', fail)
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result_title.text() == 'Export failed'
        journal = tmp_path / 'recover-failure.run.incomplete'
        assert journal.is_dir()
        assert str(journal) in window.output_result.text()
        assert 'can be removed' in window.output_result.text()
        assert window.export_bar.retry.isVisible()
        before = fixture.history_calls
        monkeypatch.setattr(ExportWriter, 'finish', finish)
        qtbot.mouseClick(window.export_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result.status == 'COMPLETE'
        assert window.result.files['metrics.csv']['rows'] == 288
        assert fixture.history_calls == before
        assert [p.name for p in tmp_path.glob('*.incomplete')] == ['recover-failure.run.incomplete']
        assert not window.result.recovery_path



def test_colliding_export_cannot_resume_or_remove_another_run(qtbot, window, tmp_path, monkeypatch):
    from copy import deepcopy
    from ops_metric_harvest.oie_export import ExportWriter
    from ops_metric_harvest.oie_run import ScaleRun
    finish = ExportWriter.finish
    def fail(*args, **kwargs):
        raise OSError('Output disk unavailable')
    with serve_fixture() as (url, fixture, _, _):
        login(qtbot, window, url)
        select_ledger(qtbot, window)
        pick_cpu(window)
        qtbot.mouseClick(window.plan_button, Qt.LeftButton)
        window.output_edit.setText(str(tmp_path))
        window.stem_edit.setText('same-name')
        monkeypatch.setattr(ExportWriter, 'finish', fail)
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        journal = tmp_path / 'same-name.run.incomplete'
        original_object = window.selected['identifier']
        saved_database = (journal / 'run.sqlite').read_bytes()
        before = fixture.history_calls
        monkeypatch.setattr(ExportWriter, 'finish', finish)
        window.back_to_plan()
        window.selected = deepcopy(window.selected)
        window.selected['identifier'] = '00000000-0000-4000-8000-999999999999'
        window.selected['resourceKey']['name'] = 'Different invented object'
        qtbot.mouseClick(window.export_button, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.result_title.text() == 'Export failed'
        assert window.result is None and window.output_result.text() == ''
        qtbot.mouseClick(window.export_bar.retry, Qt.LeftButton)
        wait_idle(qtbot, window)
        assert window.export_stack.currentIndex() == 0
        assert fixture.history_calls == before
        assert (journal / 'run.sqlite').read_bytes() == saved_database
        old = ScaleRun(journal)
        assert {row['object_id'] for row in old.coverage()} == {original_object}
        old.close()
