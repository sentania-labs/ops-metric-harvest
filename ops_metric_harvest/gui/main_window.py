"""Operations Inventory Explorer: a connected, single-object workspace."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from collections import Counter
from datetime import datetime
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QDateTime, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QFormLayout, QLineEdit, QComboBox, QStackedWidget, QTabWidget, QSplitter, QCheckBox,
    QDateTimeEdit, QSpinBox, QFileDialog, QDialog, QDialogButtonBox, QProgressBar,
    QScrollArea)

from ..session import Session
from ..client import OpsAuthError, OpsClientError, SessionExpiredError
from ..engine import Inventory, Cancelled, check_cancel, ExportPlan, object_name, metric_samples, reporter
from ..oie_run import estimate as estimate_run, recovery_note, RunExportError, RunSettings, export_object
from ..oie_csv import format_timestamp
from .theme import apply_theme
from .workers import Worker
from .widgets import label, button, pane, table, fill_table, QueryBar, Sparkline
from .certificate import inspect_certificate


def count(value, noun, plural=None):
    word = noun if value == 1 else plural or noun + 's'
    return f'{value} {word}'


def duration(seconds):
    seconds = max(1, round(seconds))
    return f'~{seconds} s' if seconds < 60 else f'~{math.ceil(seconds / 60)} min'


def forbidden_request(error):
    if not isinstance(error, OpsAuthError) or isinstance(error, SessionExpiredError):
        return None
    found = re.search(r'HTTP 403 on (GET|POST) (\S+?):', str(error))
    return f'{found[1]} /suite-api/api{found[2]}' if found else None


def display(value):
    if value is None:
        return 'Null'
    if value == '':
        return 'Empty'
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list, bool)) else str(value)


class MainWindow(QMainWindow):
    def __init__(self, theme='light', *, session_factory=Session, clock=time.time):
        super().__init__()
        self.setWindowTitle('Operations Inventory Explorer')
        self.resize(1440, 900)
        self.setMinimumSize(1000, 720)
        apply_theme(QApplication.instance(), theme)
        self.theme = theme
        self.session_factory, self.clock = session_factory, clock
        self.session = None
        self.jobs = {}
        self.workers = set()
        self.selected = None
        self.search_rows = []
        self.kinds, self.sources = {}, {}
        self.metrics, self.props = [], []
        self.picked_metrics, self.picked_props = set(), set()
        self.generation = 0
        self.preview_generation = 0
        self.result = None
        self._logout_pending = False
        self._close_pending = False
        self.trusted_certificate = None
        self.timeout, self.retries = 30, 3
        self.concurrent_requests, self.query_window_hours = 4, 24
        self.pending_resume = None
        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)
        header = QHBoxLayout()
        title = label('Operations Inventory Explorer', True)
        title.setWordWrap(False)
        header.addWidget(title)
        header.addStretch()
        self.session_button = button('Not connected', self.show_session)
        self.session_button.setEnabled(False)
        header.addWidget(self.session_button)
        header.addWidget(button('Settings', self.settings))
        layout.addLayout(header)
        nav = QHBoxLayout()
        self.nav = []
        for i, text in enumerate(['1  Inventory', '2  Metrics and Properties', '3  Export']):
            btn = button(text, lambda checked=False, index=i: self.navigate(index))
            btn.setCheckable(True)
            nav.addWidget(btn, 1)
            self.nav.append(btn)
        layout.addLayout(nav)
        self.session_note = label('Log in to read inventory.')
        layout.addWidget(self.session_note)
        self.pages = QStackedWidget()
        layout.addWidget(self.pages, 1)
        self._build_login()
        self._build_inventory()
        self._build_fields()
        self._build_export()
        self.expiry_timer = QTimer(self)
        self.expiry_timer.timeout.connect(self.check_session)
        self.expiry_timer.start(1000)
        self.refresh_controls()

    def start_job(self, key, bar, title, work, success, retry=None, *, keep_cancelled=False, on_fail=None):
        if key in self.jobs:
            return
        worker = Worker(work, self)
        self.jobs[key] = worker
        self.workers.add(worker)
        bar.running(title, worker.cancel)

        def accepted(value):
            if worker.cancelled.is_set() and not keep_cancelled:
                bar.finish('Query cancelled.')
                return
            bar.finish()
            success(value)

        def rejected(error):
            cancelled = isinstance(error, Cancelled) or worker.cancelled.is_set()
            if on_fail:
                on_fail(cancelled, error)
            if cancelled:
                bar.finish('Query cancelled.')
            else:
                bar.finish(f'{title.removesuffix("…")}: {error}', retry)
                if key == 'search' and forbidden_request(error):
                    self.show_forbidden(error)
                if isinstance(error, SessionExpiredError):
                    self.check_session()
                if key == 'sources' and 'TLS certificate verification failed' in str(error):
                    self.certificate_button.show()

        def finished():
            self.jobs.pop(key, None)
            self.workers.discard(worker)
            worker.deleteLater()
            self.refresh_controls()
            if self._logout_pending and not self.jobs:
                self._finish_logout()
        worker.succeeded.connect(accepted)
        worker.failed.connect(rejected)
        worker.finished.connect(finished)
        worker.start()
        self.refresh_controls()
        return worker

    def _build_login(self):
        page = QWidget()
        outer = QHBoxLayout(page)
        card, layout = pane('Log in to VCF Operations')
        card.setMaximumWidth(700)
        self.login_card = card
        outer.addWidget(card, 1, Qt.AlignTop)
        self.forbidden = None
        self.forbidden_card, forbidden = pane('403 Forbidden')
        self.forbidden_card.setMaximumWidth(700)
        self.forbidden_banner = label()
        self.forbidden_banner.setProperty('lattice', 'banner')
        self.forbidden_banner.setProperty('status', 'warn')
        forbidden.addWidget(self.forbidden_banner)
        self.forbidden_details = label()
        forbidden.addWidget(self.forbidden_details)
        self.forbidden_bar = QueryBar()
        forbidden.addWidget(self.forbidden_bar)
        actions = QHBoxLayout()
        actions.addWidget(button('Retry', self.retry_inventory))
        actions.addWidget(button('Copy details', lambda: QApplication.clipboard().setText(
            self.forbidden_banner.text() + '\n' + self.forbidden_details.text())))
        actions.addWidget(button('Log out', self.logout))
        actions.addStretch()
        forbidden.addLayout(actions)
        forbidden.addStretch()
        self.forbidden_card.hide()
        outer.addWidget(self.forbidden_card, 1, Qt.AlignTop)
        outer.addStretch(1)
        form = QFormLayout()
        self.server_edit = QLineEdit()
        self.server_edit.setPlaceholderText('ops.harbor.example')
        form.addRow('VCF Operations FQDN or IP', self.server_edit)
        self.source_combo = QComboBox()
        form.addRow('Authentication source', self.source_combo)
        self.sources_button = button('Read authentication sources', self.load_sources)
        form.addRow('', self.sources_button)
        self.user_edit = QLineEdit()
        form.addRow('User name', self.user_edit)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.Password)
        form.addRow('Password', self.password_edit)
        self.ca_edit = QLineEdit()
        self.ca_edit.setPlaceholderText('System trust store')
        ca = QHBoxLayout()
        ca.addWidget(self.ca_edit, 1)
        ca.addWidget(button('Add CA bundle…', self.choose_ca))
        form.addRow('Certificate validation', ca)
        layout.addLayout(form)
        self.login_bar = QueryBar()
        layout.addWidget(self.login_bar)
        self.certificate_button = button('Inspect certificate', self.inspect_certificate)
        self.certificate_button.hide()
        layout.addWidget(self.certificate_button)
        self.login_steps = label()
        self.login_steps.hide()
        layout.addWidget(self.login_steps)
        self.login_reason = label()
        layout.addWidget(self.login_reason)
        self.login_button = button('Log in', self.login)
        layout.addWidget(self.login_button, alignment=Qt.AlignLeft)
        layout.addStretch()
        self.pages.addWidget(page)
        self.server_edit.textChanged.connect(self.connection_changed)
        self.ca_edit.textChanged.connect(self.connection_changed)
        self.user_edit.textChanged.connect(self.refresh_controls)
        self.password_edit.textChanged.connect(self.refresh_controls)
        self.source_combo.currentIndexChanged.connect(self.refresh_controls)

    def connection_changed(self):
        self.source_combo.clear()
        self.trusted_certificate = None
        self.certificate_button.hide()
        self.refresh_controls()

    def make_session(self):
        server = self.server_edit.text().strip()
        parsed = urlsplit(server if '://' in server else 'https://' + server)
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError('HTTPS is required for VCF Operations.')
        if parsed.username or parsed.password or parsed.path not in ('', '/', '/suite-api/api') or parsed.query or parsed.fragment:
            raise ValueError('Use a server FQDN or IP without credentials, query or fragment.')
        return self.session_factory(server, ca_bundle=self.ca_edit.text().strip() or None,
                                    trusted_certificate=self.trusted_certificate, timeout=self.timeout, retries=self.retries)

    def choose_ca(self):
        path, _ = QFileDialog.getOpenFileName(self, 'CA bundle', '', 'PEM certificates (*.pem *.crt);;All files (*)')
        if path:
            self.ca_edit.setText(path)

    def load_sources(self):
        try:
            session = self.make_session()
        except (ValueError, OSError) as exc:
            self.login_bar.finish(str(exc), self.load_sources)
            return
        def work(stop, update):
            result = session.auth_sources()
            check_cancel(stop)
            return result
        config = (self.server_edit.text(), self.ca_edit.text())
        def done(sources):
            if config != (self.server_edit.text(), self.ca_edit.text()):
                return
            self.source_combo.clear()
            self.source_combo.addItems(sources)
            self.login_bar.finish('' if sources else 'No user name and password authentication sources returned.')
        self.start_job('sources', self.login_bar, 'Authentication source query', work, done, self.load_sources)

    def inspect_certificate(self):
        server = self.server_edit.text().strip()
        def done(cert):
            if server != self.server_edit.text().strip():
                return
            dialog = QDialog(self)
            dialog.setWindowTitle('Certificate not trusted')
            layout = QVBoxLayout(dialog)
            layout.addWidget(label(f'Certificate not trusted: {server}. No credentials sent.'))
            for name, value in [('Subject', cert.get('subject')), ('Issuer', cert.get('issuer')),
                                ('Valid from', cert.get('notBefore')), ('Valid to', cert.get('notAfter')),
                                ('SHA-256 thumbprint', cert['thumbprint'])]:
                layout.addWidget(label(f'{name}\n{value}'))
            layout.addWidget(button('Copy thumbprint', lambda: QApplication.clipboard().setText(cert['thumbprint'])))
            def trust():
                self.trusted_certificate = cert['pem']
                self.certificate_button.hide()
                dialog.accept()
                self.load_sources()
            layout.addWidget(button('Trust thumbprint for this session', trust))
            layout.addWidget(button('Add CA bundle…', lambda: (dialog.reject(), self.choose_ca())))
            layout.addWidget(button('Cancel', dialog.reject))
            dialog.resize(680, 480)
            dialog.exec()
        self.start_job('certificate', self.login_bar, f'Certificate query · {server}',
                       lambda stop, update: inspect_certificate(server, self.timeout), done, self.inspect_certificate)

    def login(self):
        try:
            session = self.session if self.session and self.session.state == 'expired' else self.make_session()
        except (ValueError, OSError) as exc:
            self.login_bar.finish(str(exc), self.login)
            return
        user, password, source = self.user_edit.text(), self.password_edit.text(), self.source_combo.currentText()
        self.password_edit.clear()
        self.login_steps.show()
        self.session_button.setText('Connecting · ' + self.server_edit.text())
        def work(stop, update):
            def stage(name):
                check_cancel(stop)
                update(name)
            try:
                stage('Connect')
                session.auth_sources()
                stage('TLS certificate')
                info = session.login(user, password, source, progress=stage)
                check_cancel(stop)
                try:
                    Inventory(session.client).probe()
                except OpsAuthError as exc:
                    if not forbidden_request(exc):
                        raise
                    return info, exc
                return info, None
            except Exception:
                session.logout()
                raise
        def done(value):
            self.session = session
            if worker.cancelled.is_set():
                self.logout()
                return
            self.login_steps.hide()
            self.session_note.clear()
            self.session_note.hide()
            if value[1]:
                self.show_forbidden(value[1])
                return
            self.navigate(0)
            self.load_filters()
            if self.pending_resume:
                plan, server = self.pending_resume
                self.pending_resume = None
                self.retry_export(plan, server)
        worker = self.start_job('login', self.login_bar, 'Log in', work, done, self.login, keep_cancelled=True)
        if worker:
            worker.update.connect(self.login_stage)
            worker.finished.connect(self._login_finished)

    def show_forbidden(self, error):
        info = self.session.info
        self.forbidden = str(error)
        self.forbidden_banner.setText(f'{forbidden_request(error)}: 403 Forbidden · {info.username} ({info.auth_source})')
        self.forbidden_details.setText(
            f'Server\n{info.server}\n\nToken acquired\n{format_timestamp(int(info.acquired_at * 1000))}\n\n'
            f'Version\nVCF Operations {info.version}\n\nPermissions\n{info.role}\n\n'
            'Token and version succeeded. The inventory read did not.')
        self.login_card.hide()
        self.forbidden_card.show()
        self.pages.setCurrentIndex(0)
        for btn in self.nav:
            btn.setChecked(False)
        self.refresh_controls()

    def clear_forbidden(self):
        self.forbidden = None
        self.forbidden_card.hide()
        self.login_card.show()

    def retry_inventory(self):
        if not self.session or not self.session.is_open():
            return
        inv = Inventory(self.session.client)
        def done(_):
            self.clear_forbidden()
            self.navigate(0)
            self.load_filters()
        self.start_job('probe', self.forbidden_bar, 'Inventory read', lambda stop, update: inv.probe(), done,
                       self.retry_inventory)

    def _login_finished(self):
        self.pending_resume = None
        if self.session is None:
            self.session_button.setText('Not connected')

    def login_stage(self, current):
        stages = ['Connect', 'TLS certificate', 'Acquire token', 'Version', 'Permissions']
        at = stages.index(current)
        self.login_steps.setText('\n\n'.join(('✓  ' if i < at else '●  ' if i == at else '○  ') + name for i, name in enumerate(stages)))

    def _build_inventory(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        split = QSplitter()
        objects, main = pane('Objects')
        find = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText('Name or resource ID')
        self.search_edit.returnPressed.connect(self.search)
        self.source_filter, self.kind_filter = QComboBox(), QComboBox()
        self.source_filter.addItem('All adapter instances', '')
        self.kind_filter.addItem('All resource kinds', '')
        self.search_button = button('Search objects', self.search)
        for widget in (self.search_edit, self.source_filter, self.kind_filter, self.search_button):
            find.addWidget(widget)
        main.addLayout(find)
        self.filter_bar = QueryBar()
        main.addWidget(self.filter_bar)
        self.source_filter_bar = QueryBar()
        main.addWidget(self.source_filter_bar)
        self.search_bar = QueryBar()
        main.addWidget(self.search_bar)
        self.objects_table = table(['Name', 'Resource kind', 'Adapter instance › path', 'Resource ID'])
        self.objects_table.itemSelectionChanged.connect(self.select_object)
        main.addWidget(self.objects_table, 1)
        self.object_count = label('Search by name or resource ID across adapter instances and resource kinds.')
        main.addWidget(self.object_count)
        split.addWidget(objects)
        selected, side = pane('Selected objects')
        self.selected_text = label('0 objects')
        side.addWidget(self.selected_text)
        self.copy_id_button = button('Copy resource ID', self.copy_id)
        side.addWidget(self.copy_id_button, alignment=Qt.AlignLeft)
        self.details_bar = QueryBar()
        side.addWidget(self.details_bar)
        self.details_text = label()
        side.addWidget(self.details_text)
        side.addWidget(label('Scope', True))
        side.addWidget(label('Selected objects only'))
        side.addStretch()
        self.clear_button = button('Remove object', self.remove_object)
        side.addWidget(self.clear_button)
        split.addWidget(selected)
        split.setSizes([950, 400])
        layout.addWidget(split, 1)
        self.inventory_reason = label()
        layout.addWidget(self.inventory_reason)
        self.fields_button = button('Metrics and Properties · 1 object', lambda: self.navigate(1))
        layout.addWidget(self.fields_button, alignment=Qt.AlignRight)
        self.pages.addWidget(page)

    def load_filters(self):
        self.load_resource_kinds()
        self.load_adapter_instances()

    def load_resource_kinds(self):
        if not self.session or not self.session.is_open():
            return
        inv = Inventory(self.session.client)
        def done(kinds):
            selected = self.kind_filter.currentData()
            self.kinds = kinds
            self.kind_filter.clear()
            self.kind_filter.addItem('All resource kinds', '')
            for key, name in sorted(kinds.items()):
                self.kind_filter.addItem(name, key)
            self.kind_filter.setCurrentIndex(max(0, self.kind_filter.findData(selected)))
        self.start_job('kind_filters', self.filter_bar, 'Resource kind query',
                       lambda stop, update: inv.resource_kinds(stop), done, self.load_resource_kinds)

    def load_adapter_instances(self):
        if not self.session or not self.session.is_open():
            return
        client = self.session.client
        def done(sources):
            selected = self.source_filter.currentData()
            self.sources = sources
            self.source_filter.clear()
            self.source_filter.addItem('All adapter instances', '')
            for key, name in sources.items():
                self.source_filter.addItem(name, key)
            self.source_filter.setCurrentIndex(max(0, self.source_filter.findData(selected)))
        self.start_job('source_filters', self.source_filter_bar, 'Adapter instance query',
                       lambda stop, update: client.list_adapter_instances(), done, self.load_adapter_instances)

    def search(self):
        if not self.session or not self.session.is_open():
            return
        inv = Inventory(self.session.client)
        query, source, kind = self.search_edit.text().strip(), self.source_filter.currentData(), self.kind_filter.currentData()
        sources = dict(self.sources)
        def work(stop, update):
            rows = inv.search(query, source, kind, stop)
            try:
                return rows, inv.paths(rows, sources, stop)
            except OpsClientError as exc:
                if isinstance(exc, SessionExpiredError):
                    raise
                return rows, None
        def done(value):
            rows, paths = value
            self.clear_forbidden()
            self.search_rows = rows
            names = Counter(object_name(o) for o in rows)
            fill_table(self.objects_table, [[object_name(o) + (' · Duplicate name' if names[object_name(o)] > 1 else ''),
                self.kinds.get(o['resourceKey']['resourceKindKey'], o['resourceKey']['resourceKindKey']),
                (paths or {}).get(o['identifier']) or (self.sources.get(reporter(o), reporter(o) or 'Unknown')
                    if names[object_name(o)] == 1 or paths is not None else 'Path query failed'),
                o['identifier']] for o in rows])
            # A new result at the same row must still be selectable by a click.
            self.objects_table.blockSignals(True)
            self.objects_table.clearSelection()
            self.objects_table.setCurrentCell(-1, -1)
            self.objects_table.blockSignals(False)
            self.object_count.setText(count(len(rows), 'object') if rows else 'No objects match.')
        self.start_job('search', self.search_bar, 'Inventory query · ' + (query or 'all objects'),
                       work, done, self.search)

    def select_object(self):
        row = self.objects_table.currentRow()
        if row < 0 or row >= len(self.search_rows):
            return
        obj = self.search_rows[row]
        if self.selected and self.selected['identifier'] == obj['identifier']:
            return
        self.clear_selection()
        self.selected = obj
        rk = obj['resourceKey']
        self.selected_text.setText(f'1 object\n\n{object_name(obj)}\n{self.kinds.get(rk["resourceKindKey"], rk["resourceKindKey"])}\n'
            f'{self.sources.get(reporter(obj), reporter(obj) or "Unknown")}\n\nResource ID\n{obj["identifier"]}\n\n'
            'Collection status\n' + ', '.join(s.get('resourceStatus') or s.get('dataState') or 'Unknown'
                                              for s in obj.get('resourceStatusStates', [])))
        self.fields_title.setText(object_name(obj) + ' · ' + self.kinds.get(rk['resourceKindKey'], rk['resourceKindKey']))
        self.load_details()
        self.refresh_controls()

    def copy_id(self):
        if self.selected:
            QApplication.clipboard().setText(self.selected['identifier'])

    def load_details(self):
        if not self.selected:
            return
        if 'details' in self.jobs:
            QTimer.singleShot(100, self.load_details)
            return
        generation, obj = self.generation, self.selected
        inv = Inventory(self.session.client)
        def done(data):
            if generation != self.generation:
                return
            self.details_text.setText('Parents\n' + (', '.join(object_name(o) for o in data['PARENT']) or 'None') +
                                      f'\n\nChildren\n{len(data["CHILD"])}')
        self.start_job('details', self.details_bar, 'Relationship query · ' + object_name(obj),
                       lambda stop, update: inv.details(obj, stop), done, self.load_details)

    def remove_object(self):
        self.objects_table.blockSignals(True)
        self.objects_table.clearSelection()
        self.objects_table.setCurrentCell(-1, -1)
        self.objects_table.blockSignals(False)
        self.clear_selection()

    def clear_selection(self):
        self.generation += 1
        self.preview_generation += 1
        for key in ('details', 'fields', 'preview'):
            if key in self.jobs:
                self.jobs[key].cancel()
        self.selected = None
        self.metrics, self.props = [], []
        self.picked_metrics.clear()
        self.picked_props.clear()
        self.selected_text.setText('0 objects')
        self.details_text.clear()
        self.fields_title.setText('Metrics and Properties')
        self.properties_bar.finish()
        self.preview_title.setText('Select a row.')
        self.preview_value.clear()
        self.preview_table.setRowCount(0)
        self.metric_table.setRowCount(0)
        self.property_table.setRowCount(0)
        self.refresh_controls()

    def _build_fields(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.fields_title = label('Metrics and Properties', True)
        layout.addWidget(self.fields_title)
        self.fields_bar = QueryBar()
        layout.addWidget(self.fields_bar)
        self.properties_bar = QueryBar()
        layout.addWidget(self.properties_bar)
        split = QSplitter()
        fields, main = pane('Metrics and Properties')
        filter_row = QHBoxLayout()
        self.field_search = QLineEdit()
        self.field_search.setPlaceholderText('Metric, stat key, property or property key')
        self.field_search.textChanged.connect(self.filter_fields)
        filter_row.addWidget(self.field_search, 1)
        self.fields_refresh = button('Read fields', self.load_fields)
        filter_row.addWidget(self.fields_refresh)
        main.addLayout(filter_row)
        self.field_tabs = QTabWidget()
        self.metric_table = table(['', 'Metric', 'Stat key', 'Unit', 'Instances', 'Latest'])
        self.property_table = table(['', 'Property', 'Property key', 'Value'])
        self.field_tabs.addTab(self.metric_table, 'Metrics')
        self.field_tabs.addTab(self.property_table, 'Properties')
        self.metric_table.itemChanged.connect(lambda item: self.pick_field(item, True))
        self.property_table.itemChanged.connect(lambda item: self.pick_field(item, False))
        self.metric_table.itemSelectionChanged.connect(self.focus_metric)
        self.property_table.itemSelectionChanged.connect(self.focus_property)
        self.field_tabs.currentChanged.connect(self.focus_field)
        main.addWidget(self.field_tabs, 1)
        split.addWidget(fields)
        side = QWidget()
        side_layout = QVBoxLayout(side)
        selected, basket = pane('Selected')
        self.basket = label('0 metrics · 0 properties')
        selected.setMinimumHeight(220)
        basket.addWidget(self.basket)
        self.basket_keys = label()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.basket_keys)
        basket.addWidget(scroll)
        side_layout.addWidget(selected, 2)
        preview, prev = pane('Preview')
        prev.setAlignment(Qt.AlignTop)
        self.preview_title = label('Select a row.')
        prev.addWidget(self.preview_title)
        self.instance_combo = QComboBox()
        self.instance_combo.currentTextChanged.connect(self.invalidate_preview)
        prev.addWidget(self.instance_combo)
        self.preview_button = button('Preview last 6 hours', self.preview)
        prev.addWidget(self.preview_button)
        self.preview_reason = label()
        prev.addWidget(self.preview_reason)
        self.preview_bar = QueryBar()
        prev.addWidget(self.preview_bar)
        self.preview_value = label()
        prev.addWidget(self.preview_value)
        self.sparkline = Sparkline()
        prev.addWidget(self.sparkline)
        self.preview_table = table(['Timestamp (UTC)', 'Value'])
        prev.addWidget(self.preview_table, 1)
        side_layout.addWidget(preview, 3)
        split.addWidget(side)
        split.setSizes([900, 460])
        layout.addWidget(split, 1)
        self.fields_reason = label()
        layout.addWidget(self.fields_reason)
        self.plan_button = button('Export plan', lambda: self.navigate(2))
        layout.addWidget(self.plan_button, alignment=Qt.AlignRight)
        self.pages.addWidget(page)

    def load_fields(self):
        if not self.selected or not self.session or not self.session.is_open():
            return
        generation, obj = self.generation, self.selected
        inv = Inventory(self.session.client)
        def done(data):
            if generation != self.generation:
                return
            self.metrics, self.props, property_error = data
            self.properties_bar.finish(
                f'Property query · {object_name(obj)}: {property_error}' if property_error else '',
                self.load_fields if property_error else None)
            self.picked_metrics.intersection_update(m['key'] for m in self.metrics)
            self.picked_props.intersection_update(p['key'] for p in self.props)
            metric_rows = []
            for m in self.metrics:
                latest = [v[-1]['data'] for v in m['latest'].values() if v]
                metric_rows.append(['', m['name'], m['key'], m['unit'], len(m['instances']) or '',
                                    display(latest[0]) if len(m['keys']) == 1 and latest else 'No data · 6 h' if not latest else 'Multiple instances'])
            fill_table(self.metric_table, metric_rows)
            fill_table(self.property_table, [['', p['name'] + (' · sensitive' if any(part in p['key'].lower() for part in ('hostname', 'ipaddress')) else ''), p['key'], display(p['value'])] for p in self.props])
            for widget, fields, picked in [(self.metric_table, self.metrics, self.picked_metrics),
                                           (self.property_table, self.props, self.picked_props)]:
                widget.blockSignals(True)
                for row, field in enumerate(fields):
                    item = widget.item(row, 0)
                    item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked if field['key'] in picked else Qt.Unchecked)
                widget.blockSignals(False)
            self.filter_fields()
            self.refresh_controls()
        self.start_job('fields', self.fields_bar, 'Field query · ' + object_name(obj),
                       lambda stop, update: inv.fields(obj, stop), done, self.load_fields)

    def filter_fields(self):
        query = self.field_search.text().casefold()
        for widget, fields in [(self.metric_table, self.metrics), (self.property_table, self.props)]:
            for i, field in enumerate(fields):
                widget.setRowHidden(i, query not in (field['name'] + ' ' + field['key']).casefold())

    def pick_field(self, item, metric):
        if item.column() != 0:
            return
        fields, picked = (self.metrics, self.picked_metrics) if metric else (self.props, self.picked_props)
        key = fields[item.row()]['key']
        if item.checkState() == Qt.Checked:
            picked.add(key)
        else:
            picked.discard(key)
        self.refresh_controls()

    def focus_field(self):
        self.focus_metric() if self.field_tabs.currentIndex() == 0 else self.focus_property()

    def invalidate_preview(self):
        self.preview_generation += 1
        if hasattr(self, 'preview_table'):
            self.preview_table.setRowCount(0)
            self.preview_value.clear()
            self.sparkline.set_points([])

    def focus_metric(self):
        self.preview_generation += 1
        self.sparkline.set_points([])
        row = self.metric_table.currentRow()
        self.instance_combo.clear()
        self.preview_value.clear()
        self.preview_table.setRowCount(0)
        if 0 <= row < len(self.metrics):
            m = self.metrics[row]
            self.preview_title.setText(m['name'] + '\n' + m['key'])
            self.instance_combo.addItems(m['keys'])
        self.refresh_controls()

    def focus_property(self):
        self.preview_generation += 1
        row = self.property_table.currentRow()
        self.preview_table.setRowCount(0)
        if 0 <= row < len(self.props):
            p = self.props[row]
            self.preview_title.setText(p['name'] + '\n' + p['key'])
            self.preview_value.setText('Value\n' + display(p['value']) + '\n\nTimestamp (UTC)\n' +
                                     (format_timestamp(p['timestamp']) if p['timestamp'] is not None else 'Not returned'))
        self.refresh_controls()

    def preview(self):
        if not self.selected or not self.instance_combo.currentText():
            return
        obj, key = self.selected, self.instance_combo.currentText()
        generation, end = self.preview_generation, int(self.clock() * 1000)
        inv = Inventory(self.session.client)
        def done(stats):
            if generation != self.preview_generation:
                return
            rows = list(metric_samples(stats, end - 21600000, end))
            self.sparkline.set_points([(t, v) for t, v, _, _ in rows])
            fill_table(self.preview_table, [(format_timestamp(t), display(value)) for t, value, _, _ in rows])
            self.preview_value.setText(f'Last 6 h · {len(rows)} samples · UTC' if rows else 'No data · 6 h')
        self.start_job('preview', self.preview_bar, 'History query · ' + object_name(obj) + ' · ' + key,
                       lambda stop, update: inv.preview(obj, key, end, stop), done, self.preview)

    def _build_export(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        self.export_stack = QStackedWidget()
        layout.addWidget(self.export_stack, 1)
        plan_page = QWidget()
        plan = QHBoxLayout(plan_page)
        scope, scope_layout = pane('Scope')
        self.scope_text = label()
        scope_layout.addWidget(self.scope_text)
        self.plan_keys = label()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.plan_keys)
        scope_layout.addWidget(scroll, 1)
        plan.addWidget(scope, 1)
        when, when_layout = pane('Time range and rollup')
        self.export_metrics = QCheckBox('Metrics · time series')
        self.export_props = QCheckBox('Properties · current values')
        self.export_metrics.setChecked(True)
        self.export_props.setChecked(True)
        when_layout.addWidget(self.export_metrics)
        when_layout.addWidget(self.export_props)
        self.range_combo = QComboBox()
        self.range_combo.addItems(['Last 24 hours', 'Last 7 days', 'Last 30 days', 'Custom'])
        when_layout.addWidget(self.range_combo)
        form = QFormLayout()
        self.from_edit, self.to_edit = QDateTimeEdit(), QDateTimeEdit()
        for widget in (self.from_edit, self.to_edit):
            widget.setTimeSpec(Qt.UTC)
            widget.setDisplayFormat('yyyy-MM-dd HH:mm:ss')
            widget.setCalendarPopup(True)
        form.addRow('From (UTC)', self.from_edit)
        form.addRow('To (exclusive, UTC)', self.to_edit)
        self.local_range = label()
        form.addRow(self.local_range)
        self.rollup_combo = QComboBox()
        self.rollup_combo.addItems(['NONE', 'AVG', 'MIN', 'MAX', 'SUM', 'LATEST', 'COUNT'])
        self.interval_combo = QComboBox()
        for value, name in [(300, '5 minutes'), (900, '15 minutes'), (3600, '1 hour'), (86400, '1 day')]:
            self.interval_combo.addItem(name, value)
        form.addRow('Rollup type', self.rollup_combo)
        form.addRow('Interval', self.interval_combo)
        when_layout.addLayout(form)
        self.range_reason = label()
        when_layout.addWidget(self.range_reason)
        when_layout.addWidget(label('NONE: samples at the stored interval.'))
        when_layout.addStretch()
        plan.addWidget(when, 1)
        estimate, est = pane('Estimate')
        self.estimate_text = label()
        est.addWidget(self.estimate_text)
        est.addWidget(label('Names and resource IDs\nOriginal'))
        est.addWidget(label('Output', True))
        self.output_edit = QLineEdit(str(Path.home() / 'Documents' / 'Operations exports'))
        est.addWidget(self.output_edit)
        est.addWidget(button('Choose folder…', self.choose_folder))
        self.stem_edit = QLineEdit('export')
        est.addWidget(self.stem_edit)
        self.include_objects = QCheckBox('Include objects.csv')
        self.include_objects.setChecked(True)
        self.manifest_check = QCheckBox('Include manifest.json')
        est.addWidget(self.include_objects)
        est.addWidget(self.manifest_check)
        self.output_files = label()
        est.addWidget(self.output_files)
        est.addStretch()
        plan.addWidget(estimate, 1)
        self.export_stack.addWidget(plan_page)
        result_page = QWidget()
        results = QVBoxLayout(result_page)
        self.result_title = label('Export', True)
        results.addWidget(self.result_title)
        self.progress = QProgressBar()
        results.addWidget(self.progress)
        self.export_bar = QueryBar()
        results.addWidget(self.export_bar)
        self.result_table = table(['Object', 'Stat key or property key', 'Requested', 'Returned', 'Result', 'Interval (s)', 'Range (UTC)'])
        results.addWidget(self.result_table, 1)
        self.output_result = label()
        results.addWidget(self.output_result)
        actions = QHBoxLayout()
        self.show_folder_button = button('Show in folder', self.show_folder)
        actions.addWidget(self.show_folder_button)
        self.back_plan_button = button('Export plan', self.back_to_plan)
        actions.addWidget(self.back_plan_button)
        actions.addStretch()
        results.addLayout(actions)
        self.export_stack.addWidget(result_page)
        self.export_reason = label()
        layout.addWidget(self.export_reason)
        self.export_button = button('Export', self.export)
        layout.addWidget(self.export_button, alignment=Qt.AlignRight)
        self.pages.addWidget(page)
        self.range_combo.currentIndexChanged.connect(self.set_range)
        for widget in (self.from_edit, self.to_edit):
            widget.dateTimeChanged.connect(self.update_plan)
        for widget in (self.rollup_combo, self.interval_combo):
            widget.currentIndexChanged.connect(self.update_plan)
        for widget in (self.export_metrics, self.export_props, self.include_objects, self.manifest_check):
            widget.toggled.connect(self.update_plan)
        for widget in (self.output_edit, self.stem_edit):
            widget.textChanged.connect(self.update_plan)
        self.set_range()

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, 'Export folder', self.output_edit.text())
        if folder:
            self.output_edit.setText(folder)

    def set_range(self):
        index = self.range_combo.currentIndex()
        if index < 3:
            end = int(self.clock()) * 1000
            self.from_edit.blockSignals(True)
            self.to_edit.blockSignals(True)
            self.from_edit.setDateTime(QDateTime.fromMSecsSinceEpoch(end - [1, 7, 30][index] * 86400000, Qt.UTC))
            self.to_edit.setDateTime(QDateTime.fromMSecsSinceEpoch(end, Qt.UTC))
            self.from_edit.blockSignals(False)
            self.to_edit.blockSignals(False)
        self.update_plan()

    def selected_fields(self):
        metrics = [m for m in self.metrics if m['key'] in self.picked_metrics and self.export_metrics.isChecked()]
        props = [p for p in self.props if p['key'] in self.picked_props and self.export_props.isChecked()]
        return metrics, props

    def update_plan(self):
        if not hasattr(self, 'export_button'):
            return
        metrics, props = self.selected_fields()
        series = sum(len(m['keys']) for m in metrics)
        begin, end = self.from_edit.dateTime().toMSecsSinceEpoch(), self.to_edit.dateTime().toMSecsSinceEpoch()
        rollup = self.rollup_combo.currentText()
        custom = self.range_combo.currentIndex() == 3
        self.from_edit.setEnabled(bool(metrics) and custom)
        self.to_edit.setEnabled(bool(metrics) and custom)
        self.range_combo.setEnabled(bool(metrics))
        self.rollup_combo.setEnabled(bool(metrics))
        self.interval_combo.setEnabled(bool(metrics) and rollup != 'NONE')
        self.interval_combo.setItemText(0, 'Collection interval' if rollup == 'NONE' else '5 minutes')
        if rollup == 'NONE':
            self.interval_combo.blockSignals(True)
            self.interval_combo.setCurrentIndex(0)
            self.interval_combo.blockSignals(False)
        self.range_reason.setText('Properties use current values; no history query.' if not metrics else
            ('Custom enables From and To. ' if not custom else '') + ('NONE uses the stored interval.' if rollup == 'NONE' else ''))
        self.local_range.setText('Local: ' + datetime.fromtimestamp(begin/1000).astimezone().strftime('%b %d %H:%M %Z') +
                                ' to ' + datetime.fromtimestamp(end/1000).astimezone().strftime('%b %d %H:%M %Z'))
        if self.selected:
            self.scope_text.setText('Objects · 1\n\n' + object_name(self.selected) + '\nSelected objects only\n\n'
                f'{count(len(metrics), "metric")} · {count(len(props), "property", "properties")} · {series} series')
        else:
            self.scope_text.setText('0 objects')
        self.plan_keys.setText('\n\n'.join(m['name'] + '\n' + m['key'] for m in metrics + props))
        interval = self.interval_combo.currentData() if rollup != 'NONE' else None
        span = max(0, end - begin)
        if interval:
            estimate = f'~{math.ceil(span / (interval * 1000)) * series:,}'
        else:
            spacings = []
            for metric in metrics:
                for key in metric['keys']:
                    samples = metric['latest'].get(key, [])
                    spacing = samples[-1]['timestamp'] - samples[-2]['timestamp'] if len(samples) >= 2 else 0
                    if spacing > 0:
                        spacings.append(spacing)
            estimate = (f'~{sum(math.ceil(span / spacing) for spacing in spacings):,} · latest sample intervals'
                        if len(spacings) == series and series else 'Unknown · stored interval')
        client = self.session.client if self.session and self.session.client else None
        timed = None
        if self.selected and client and client.timed_calls and (series or props):
            plan = self.current_plan()
            timed = estimate_run([replace(plan, end=max(plan.end, plan.begin))],
                             RunSettings(self.concurrent_requests, self.query_window_hours * 3600),
                             client.timed_seconds / client.timed_calls)['seconds']
        self.estimate_text.setText(f'Objects  {int(self.selected is not None)}\n\nMetric series  {series}\n\nSamples, estimate  {estimate if series else "0"}\n\nProperty values  {len(props)}\n\nDuration  {duration(timed) if timed is not None else "Unknown"}')
        files = (['metrics.csv'] if metrics else []) + (['properties.csv'] if props else [])
        if self.include_objects.isChecked():
            files.append('objects.csv')
        simple = files == ['metrics.csv'] and not self.manifest_check.isChecked()
        if not simple:
            files += ['coverage.csv', 'README.txt'] + (['manifest.json'] if self.manifest_check.isChecked() else [])
        self.output_files.setText(('metrics.csv' if simple else self.stem_edit.text() + '.zip') + '\n\n' + '\n'.join(files))
        reason = ''
        if not self.selected:
            reason = 'Select one object.'
        elif not (metrics or props):
            reason = 'Select at least one metric or property.'
        elif metrics and begin >= end:
            reason = 'From must be before To.'
        elif not self.output_edit.text().strip():
            reason = 'Choose an export folder.'
        elif not self.stem_edit.text().strip():
            reason = 'An export name is required.'
        elif 'export' in self.jobs:
            reason = 'Export running. Cancel export to keep the returned data.'
        elif not self.session or not self.session.is_open():
            reason = 'Log in to export.'
        self.export_reason.setText(reason)
        self.export_button.setEnabled(not reason)
        self.export_button.setText(f'Export {series} series, {len(props)} property ' + ('value' if len(props) == 1 else 'values'))
        self.export_button.setVisible(self.export_stack.currentIndex() == 0)

    def current_plan(self):
        metrics, props = self.selected_fields()
        obj = deepcopy(self.selected)
        rk = obj['resourceKey']['resourceKindKey']
        return ExportPlan(obj, tuple(deepcopy(metrics)), tuple(deepcopy(props)),
            self.from_edit.dateTime().toMSecsSinceEpoch(), self.to_edit.dateTime().toMSecsSinceEpoch(),
            self.rollup_combo.currentText(), self.interval_combo.currentData() if self.rollup_combo.currentText() != 'NONE' else None,
            self.output_edit.text().strip(), self.stem_edit.text().strip(),
            self.sources.get(reporter(obj), ''), self.kinds.get(rk, rk),
            self.manifest_check.isChecked(), self.include_objects.isChecked())

    def export(self):
        self.set_range()
        self._run_export(self.current_plan())

    def retry_export(self, plan, server):
        if not self.session or not self.session.is_open():
            self.pending_resume = (plan, server)
            self.pages.setCurrentIndex(0)
            self.login_bar.finish('Log in to resume the export.')
            return
        if self.session.client.server != server:
            self.export_bar.finish('Resume requires ' + server + '.', lambda: self.retry_export(plan, server))
            return
        self._run_export(plan, resume=True)

    def _run_export(self, plan, resume=False):
        obj = plan.obj
        client = self.session.client
        settings = RunSettings(self.concurrent_requests, self.query_window_hours * 3600, client.retries)
        self.result = None
        self.result_table.setRowCount(0)
        self.result_title.setText('NOT FINISHED · ' + object_name(obj))
        self.output_result.setText(str(Path(plan.directory) / (plan.stem + '.run.incomplete')))
        self.export_stack.setCurrentIndex(1)
        self.pages.setCurrentIndex(3)
        for index, nav_button in enumerate(self.nav):
            nav_button.setChecked(index == 2)
        self.progress.setValue(0)
        self.progress.setFormat('%p%')
        recovery = Path(plan.directory) / (plan.stem + '.run.incomplete')
        failed_recovery = False
        def retry_failed():
            if failed_recovery:
                self.retry_export(plan, client.server)
            else:
                self.back_to_plan()
        def failed(cancelled, error):
            nonlocal failed_recovery
            failed_recovery = (isinstance(error, RunExportError) and
                               error.recovery_path == str(recovery.absolute()) and
                               (recovery / 'run.sqlite').is_file())
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress.setFormat('NOT FINISHED')
            self.result_title.setText('Export cancelled' if cancelled else 'Export failed')
            self.output_result.setText(recovery_note(recovery) if failed_recovery else '')
        def done(value):
            result, details = value
            self.result = result
            finished = sum(d['outcome'] not in ('failed', 'denied', 'cancelled') for d in details)
            self.progress.setRange(0, 100)
            self.progress.setValue(round(100 * finished / len(details)) if result.files else 0)
            self.progress.setFormat('COMPLETE' if result.status == 'COMPLETE' else 'NOT FINISHED')
            stopped = ' · session expired' if any(d.get('expired') for d in details) else ''
            self.result_title.setText({'COMPLETE': 'Export complete', 'PARTIAL': 'Export partial' + stopped,
                                       'CANCELLED': 'Export cancelled · partial' + stopped}[result.status])
            if result.status == 'CANCELLED' and not result.files:
                self.result_title.setText('Saving cancelled · NOT FINISHED')
            fill_table(self.result_table, [[object_name(obj), d['field_key'], '1 series' if d['field_type'] == 'metric' else '1 value',
                str(d.get('samples', 1 if d['outcome'] in ('returned', 'empty') else 0)),
                d['reason'] or d['outcome'], d.get('actual_interval_seconds', ''),
                (format_timestamp(d['first_timestamp']) + ' to ' + format_timestamp(d['last_timestamp'])) if d.get('first_timestamp') is not None else ''] for d in details])
            self.output_result.setText(result.path + '\n\n' + '\n'.join(f'{name} · {count(info["rows"], "row")}' for name, info in result.files.items()))
            if result.recovery_path:
                self.output_result.setText(self.output_result.text() + '\n\n' + recovery_note(result.recovery_path))
            if result.status != 'COMPLETE':
                self.export_bar.finish('Partial output saved.' if result.files else 'Saving cancelled. Nothing was published.', lambda: self.retry_export(plan, client.server))
                missing = sum(d['outcome'] in ('failed', 'denied', 'cancelled') for d in details)
                self.export_bar.retry.setText(('Log in and resume' if stopped else 'Resume export') + ' · ' + count(missing, 'pair')
                                              if missing else 'Resume saving export')
            self.check_session()
        worker = self.start_job('export', self.export_bar, 'Export · ' + object_name(obj),
            lambda stop, update: export_object(client, plan, stop, update, settings, resume),
            done, retry_failed, keep_cancelled=True, on_fail=failed)
        if worker:
            def show_progress(value):
                if value.phase == 'package':
                    self.progress.setRange(0, 0)
                    self.result_title.setText('Saving export · NOT FINISHED')
                    return
                self.progress.setValue(round(100 * value.completed / value.total))
                remaining = duration(value.seconds_remaining) if value.seconds_remaining is not None else 'Unknown'
                self.output_result.setText(str(Path(plan.directory) / (plan.stem + '.run.incomplete')) +
                    f'\nNOT FINISHED · {value.completed} / {value.total} pairs · {value.samples:,} samples' +
                    f'\n{value.pairs_per_second * 60:.1f} pairs/min · Time left {remaining}' +
                    f'\nRetried requests {value.retries} · Failed pairs {value.failed} · Empty pairs {value.empty}')
            worker.update.connect(show_progress)
            self.export_bar.cancel.setText('Cancel export · keep returned data')
        self.update_plan()

    def back_to_plan(self):
        self.export_stack.setCurrentIndex(0)
        self.update_plan()

    def show_folder(self):
        if self.result:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.result.path).parent)))

    def navigate(self, index):
        if not self.session:
            return
        if index == 1 and not self.selected:
            return
        self.pages.setCurrentIndex(index + 1)
        if index == 1 and not self.metrics and not self.props:
            self.load_fields()
        if index == 2:
            self.set_range()
        for i, btn in enumerate(self.nav):
            btn.setChecked(i == index)

    def refresh_controls(self):
        if not hasattr(self, 'export_button'):
            return
        connected = self.session is not None and self.session.state == 'open'
        ready = connected and not self._logout_pending
        self.nav[0].setEnabled(self.session is not None)
        self.nav[1].setEnabled(self.selected is not None)
        self.nav[2].setEnabled(self.selected is not None)
        self.session_button.setEnabled(self.session is not None)
        self.search_button.setEnabled(ready and 'search' not in self.jobs)
        self.fields_button.setEnabled(self.selected is not None)
        self.clear_button.setEnabled(self.selected is not None)
        self.copy_id_button.setEnabled(self.selected is not None)
        self.fields_refresh.setEnabled(ready and self.selected is not None and 'fields' not in self.jobs)
        self.sources_button.setEnabled(bool(self.server_edit.text().strip()) and not any(k in self.jobs for k in ('sources', 'login', 'certificate')))
        login_reason = ('Log in running.' if 'login' in self.jobs else
            'Authentication source query running.' if 'sources' in self.jobs else
            'FQDN or IP required.' if not self.server_edit.text().strip() else
            'Read authentication sources.' if not self.source_combo.count() else
            'FQDN, user name and password required.' if not all((self.server_edit.text().strip(), self.user_edit.text(), self.password_edit.text())) else '')
        self.login_reason.setText(login_reason)
        self.login_button.setEnabled(not login_reason)
        self.server_edit.setEnabled('login' not in self.jobs and self.session is None)
        self.ca_edit.setEnabled('login' not in self.jobs and self.session is None)
        self.inventory_reason.setText('Select one object.' if self.selected is None else 'One object per export.')
        selected_count = len(self.picked_metrics) + len(self.picked_props)
        self.plan_button.setEnabled(selected_count > 0)
        self.fields_reason.setText('Select at least one metric or property.' if not selected_count else '')
        self.basket.setText(count(len(self.picked_metrics), 'metric') + ' · ' + count(len(self.picked_props), 'property', 'properties'))
        self.basket_keys.setText('\n\n'.join(m['name'] + '\n' + m['key'] for m in self.metrics + self.props
            if m['key'] in (self.picked_metrics if m in self.metrics else self.picked_props)))
        is_metric = self.field_tabs.currentIndex() == 0
        self.instance_combo.setVisible(is_metric)
        self.preview_button.setVisible(is_metric)
        self.preview_table.setVisible(is_metric)
        self.sparkline.setVisible(is_metric)
        reason = ('History query running.' if 'preview' in self.jobs else 'Log in to read history.' if not ready else
                  'Select a metric row.' if not self.instance_combo.count() else '')
        self.preview_button.setEnabled(not reason)
        self.preview_reason.setText(reason if is_metric else '')
        self.show_folder_button.setEnabled(self.result is not None)
        self.back_plan_button.setEnabled('export' not in self.jobs)
        if connected and self.session.info:
            info = self.session.info
            who = f'{info.username} · {urlsplit(info.server).netloc}'
            self.session_button.setText(f'403 Forbidden · {who}' if self.forbidden else
                f'Connected · {who} · VCF Operations {info.version} · {info.role}')
        warn = bool(self.forbidden) or (self.session is not None and self.session.state == 'expired')
        if self.session_button.property('status') != ('warn' if warn else ''):
            self.session_button.setProperty('status', 'warn' if warn else '')
            self.session_button.style().unpolish(self.session_button)
            self.session_button.style().polish(self.session_button)
        self.update_plan()

    def check_session(self):
        if self.session and not self._logout_pending and not self.session.is_open():
            self.clear_forbidden()
            self.session_button.setText('Session expired · ' + self.session.server)
            self.session_note.show()
            self.session_note.setText('Session expired. Log in to continue. Selection and returned data are kept.')
            self.refresh_controls()

    def show_session(self):
        if not self.session:
            return
        if self.session.state == 'expired':
            self.pages.setCurrentIndex(0)
            self.refresh_controls()
            return
        info = self.session.info
        dialog = QDialog(self)
        dialog.setWindowTitle('Connected')
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        for name, value in [('User name', info.username), ('Server', info.server), ('Authentication source', info.auth_source),
                            ('Version', 'VCF Operations ' + info.version), ('Build', info.build or 'Not returned'),
                            ('Role', info.role), ('Roles', ', '.join(info.roles)), ('Certificate validation', info.trust),
                            ('Token acquired', format_timestamp(int(info.acquired_at*1000))),
                            ('Token expires', format_timestamp(int(info.expires_at*1000)) if info.expires_at else 'Not returned')]:
            form.addRow(name, label(value))
        layout.addLayout(form)
        layout.addWidget(button('Log out', lambda: (dialog.accept(), self.logout())))
        layout.addWidget(button('Close', dialog.accept))
        dialog.resize(650, 480)
        dialog.exec()

    def logout(self):
        self._logout_pending = True
        for worker in self.jobs.values():
            worker.cancel()
        self.session_note.show()
        self.session_note.setText('Logging out. Waiting for current requests to finish.')
        self.refresh_controls()
        if not self.jobs:
            self._finish_logout()

    def _finish_logout(self):
        self._logout_pending = False
        self.pending_resume = None
        session, self.session = self.session, None
        self.trusted_certificate = None
        self.password_edit.clear()
        self.clear_forbidden()
        self.clear_selection()
        self.search_rows = []
        self.kinds, self.sources = {}, {}
        for widget, text in ((self.kind_filter, 'All resource kinds'),
                             (self.source_filter, 'All adapter instances')):
            widget.clear()
            widget.addItem(text, '')
        for bar in (self.filter_bar, self.source_filter_bar, self.properties_bar):
            bar.finish()
        self.objects_table.setRowCount(0)
        self.pages.setCurrentIndex(0)
        self.session_button.setText('Not connected')
        self.session_note.setText('Log in to read inventory.')
        if session:
            self.start_job('logout', self.login_bar, 'Log out', lambda stop, update: session.logout(),
                           lambda confirmed: self.login_bar.finish('' if confirmed else 'Logged out locally. Token release was not confirmed.'))
        if self._close_pending:
            QTimer.singleShot(100, self.close)
        self.refresh_controls()

    def settings(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Settings')
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        theme = QComboBox()
        theme.addItems(['light', 'dark'])
        theme.setCurrentText(self.theme)
        timeout, retries = QSpinBox(), QSpinBox()
        timeout.setRange(1, 300)
        timeout.setValue(self.timeout)
        retries.setRange(1, 5)
        retries.setValue(self.retries)
        form.addRow('Theme', theme)
        form.addRow('Request timeout (seconds)', timeout)
        form.addRow('Attempts per request', retries)
        concurrency, window = QSpinBox(), QSpinBox()
        concurrency.setRange(1, 16)
        concurrency.setValue(self.concurrent_requests)
        window.setRange(1, 168)
        window.setValue(self.query_window_hours)
        form.addRow('Concurrent requests', concurrency)
        form.addRow('Stats query window (hours)', window)
        layout.addLayout(form)
        layout.addWidget(label('Timeout and attempts apply at the next log in. Export limits apply to new exports.'))
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec():
            self.theme, self.timeout, self.retries = theme.currentText(), timeout.value(), retries.value()
            self.concurrent_requests, self.query_window_hours = concurrency.value(), window.value()
            apply_theme(QApplication.instance(), self.theme)
            self.update_plan()

    def closeEvent(self, event):
        if self.jobs or self.session:
            self._close_pending = True
            if not self._logout_pending and 'logout' not in self.jobs:
                self.logout()
            else:
                QTimer.singleShot(100, self.close)
            event.ignore()
            return
        event.accept()
