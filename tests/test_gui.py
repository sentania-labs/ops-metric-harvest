"""Walk the real Qt controls with invented HTTP data and observe saved files."""
import zipfile

import pytest
from PySide6.QtCore import Qt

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


def test_preset_range_follows_clock_when_plan_opens(qtbot):
    now = [EPOCH_MS / 1000]
    win = MainWindow(clock=lambda: now[0])
    qtbot.addWidget(win)
    first = win.to_edit.dateTime().toMSecsSinceEpoch()
    now[0] += 3 * 3600
    win.set_range()
    assert win.to_edit.dateTime().toMSecsSinceEpoch() == first + 3 * 3600 * 1000
    assert win.to_edit.dateTime().toMSecsSinceEpoch() - win.from_edit.dateTime().toMSecsSinceEpoch() == 86400000
