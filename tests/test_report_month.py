"""验证后台固定报表月份、跨月展示与恢复自动当月，所有写入均使用隔离数据库。"""

from datetime import datetime
from pathlib import Path
import re

import pytest
from playwright.sync_api import expect

from backend import create_app
from backend.db import connect_database
from tests.test_api import production_payload, settings_payload


def seed_months(client, clock):
    """准备跨月报表；client、clock 为隔离环境；无返回值，写入不同月份的产量、计划和出货。"""
    clock['now'] = datetime.fromisoformat('2026-12-01T12:00:00+00:00')
    for day, quantity, stopped in [('2026-11-01', 100, 1), ('2026-11-30', 200, 2), ('2026-12-01', 900, 9)]:
        draft = production_payload(client, day)
        draft['lines'][2].update(actual_qty=quantity, defect_qty=0, planned_hours=10, abnormal_hours=stopped)
        draft['monthly_plan'] = {'month': day[:7], 'planned_qty': 1000 if day[:7] == '2026-11' else 5000}
        assert client.put('/api/production/' + day, json=draft).status_code == 200
    for month, quantity in [('2026-11', 250), ('2026-12', 800)]:
        assert client.put('/api/sales/' + month, json={
            'version': client.get('/api/editor').get_json()['version'], 'order_qty': 1000,
            'items': [{'part_no': month, 'quantity': quantity}]}).status_code == 200


def save_report_month(client, month):
    """保存展示月份；client 为隔离接口、month 为月份或空值；返回 HTTP 响应。"""
    return client.put('/api/settings', json={**settings_payload(client), 'report_month': month})


def test_december_first_can_show_complete_november_without_changing_current_data(client, clock, app):
    """验证用户跨月场景；client、clock、app 为隔离环境；断言所有月报一致、每日数据独立及配置持久化。"""
    seed_months(client, clock)
    current = client.get('/api/dashboard').get_json()
    assert current['lines'][2]['monthly_qty'] == 900
    assert save_report_month(client, '2026-11').status_code == 200
    report = client.get('/api/dashboard').get_json()
    assert (report['business_date'], report['production_date']) == ('2026-12-01', '2026-11-30')
    assert (report['report_month'], report['report_end_date']) == ('2026-11', '2026-11-30')
    assert len(report['trend']['dates']) == 30
    assert report['trend']['dates'][0] == '2026-11-01'
    assert report['trend']['period_total'] == report['lines'][2]['monthly_qty'] == 300
    assert report['lines'][2]['monthly_planned_hours'] == 20
    assert report['lines'][2]['runtime_rate'] == 85
    assert report['sales']['shipped_qty'] == 250
    assert report['sales']['ranking'][0]['part_no'] == '2026-11'
    assert report['overview']['actual_qty'] == 300
    assert report['overview']['planned_qty'] == 1000
    assert report['overview']['completion_rate'] == 30
    for field in ('inventory', 'safety_days', 'production_date', 'business_date', 'server_time'):
        assert report[field] == current[field]
    assert report['lines'][2]['yesterday_qty'] == current['lines'][2]['yesterday_qty'] == 200
    assert report['lines'][2]['status'] == current['lines'][2]['status']
    editor = client.get('/api/editor').get_json()
    assert editor['date'] == '2026-12-01' and editor['month'] == '2026-12'
    assert editor['settings']['_audit']['modified_by_name'] == '管理员'
    # 旧客户端省略字段时保留设置；重启与再次跨月也不解除固定月份。
    assert client.put('/api/settings', json=settings_payload(client)).status_code == 200
    clock['now'] = datetime.fromisoformat('2027-01-01T12:00:00+00:00')
    restarted = create_app({'TESTING': True, 'DATABASE': app.config['DATABASE'],
                            'NOW_PROVIDER': lambda: clock['now']}).test_client()
    assert restarted.get('/api/dashboard').get_json()['trend']['period_total'] == 300
    assert save_report_month(client, None).status_code == 200
    automatic = client.get('/api/dashboard').get_json()
    assert automatic['report_month'] == '2027-01'
    assert automatic['trend']['dates'] == ['2027-01-01']
    assert automatic['sales']['shipped_qty'] is None
    # 恢复自动月份不修改历史日报与月计划。
    assert production_payload(client, '2026-11-30')['lines'][2]['actual_qty'] == 200


@pytest.mark.parametrize('invalid', ['2026-13', '2026-1', '2026-12', '2026-11-01', 0, False, [], {}])
def test_invalid_report_month_is_atomic(client, invalid):
    """验证格式与未来月份；client 为接口、invalid 为非法值；断言拒绝时版本及全部数据不变。"""
    before = client.get('/api/editor').get_json()
    assert save_report_month(client, invalid).status_code == 400
    assert client.get('/api/editor').get_json() == before


@pytest.mark.parametrize('instant,zone,month,end', [
    ('2026-12-01T02:00:00+00:00', 'America/Detroit', None, '2026-11-30'),
    ('2027-01-01T00:00:00+00:00', 'Asia/Shanghai', '2026-12', '2026-12-31'),
    ('2028-03-01T12:00:00+00:00', 'UTC', '2028-02', '2028-02-29'),
    ('2026-11-21T12:00:00+00:00', 'UTC', '2026-11', '2026-11-21'),
])
def test_report_month_uses_business_timezone_and_calendar(client, clock, instant, zone, month, end):
    """验证月份边界；参数为隔离环境及时间样例；断言业务时区、跨年和闰月截止日正确。"""
    clock['now'] = datetime.fromisoformat(instant)
    draft = settings_payload(client)
    draft.update(timezone=zone, report_month=month)
    assert client.put('/api/settings', json=draft).status_code == 200
    report = client.get('/api/dashboard').get_json()
    assert report['report_end_date'] == end
    assert report['trend']['dates'][-1] == end
    assert len(report['trend']['dates']) == int(end[-2:])


def test_legacy_database_adds_automatic_month_and_preserves_existing_settings(tmp_path, clock):
    """验证旧库升级；tmp_path、clock 为隔离环境；断言默认跟随当月且保留原配置与版本。"""
    path = tmp_path / 'legacy.sqlite3'
    schema = (Path(__file__).resolve().parents[1] / 'backend/schema.sql').read_text(encoding='utf-8')
    with connect_database(path) as db:
        db.executescript(schema.replace('    report_month TEXT,\n', ''))
        db.execute("INSERT INTO screen_settings(id,timezone,version,updated_at) VALUES(1,'UTC',12,?)",
                   (clock['now'].isoformat(),))
    migrated = create_app({'TESTING': True, 'DATABASE': str(path), 'NOW_PROVIDER': lambda: clock['now']}).test_client()
    report = migrated.get('/api/dashboard').get_json()
    assert report['report_month'] == '2026-11' and report['version'] == 12
    with connect_database(path) as db:
        assert db.execute('SELECT report_month FROM screen_settings').fetchone()[0] is None


@pytest.mark.parametrize('width', [1440, 375])
def test_report_month_setting_updates_screen_and_can_restore_automatic(ui_context, live_server, client, clock, width):
    """验证真实页面；参数为隔离浏览器、服务、接口、时钟及宽度；断言草稿隔离、轮询生效及清空恢复。"""
    seed_months(client, clock)
    editor = ui_context.new_page()
    editor.set_viewport_size({'width': width, 'height': 720})
    screen = ui_context.new_page()
    errors = []
    editor.on('pageerror', lambda error: errors.append(str(error)))
    screen.on('pageerror', lambda error: errors.append(str(error)))
    screen.goto(live_server + '/screen')
    expect(screen.locator('#trendTotal')).to_have_text('本月累计：900（件）')
    editor.goto(live_server + '/edit')
    editor.get_by_role('tab', name='流程与设置', exact=True).click()
    control = editor.get_by_label('大屏报表月份', exact=True)
    expect(control).to_have_attribute('placeholder', '自动跟随当月')
    control.fill('2026 年 11 月')
    control.press('Enter')
    expect(editor.get_by_test_id('save-status')).to_contain_text('1 处修改')
    assert client.get('/api/dashboard').get_json()['report_month'] == '2026-12'
    editor.get_by_test_id('save-button').click()
    expect(editor.get_by_test_id('save-status')).to_have_text('所有修改已保存')
    expect(screen.locator('#trendHeading')).to_have_text('2026年11月产线产量趋势图', timeout=10000)
    expect(screen.locator('#trendTotal')).to_have_text('11月累计：300（件）')
    expect(screen.locator('#shippedQty')).to_have_text('250')
    expect(screen.locator('#overviewPeriod')).to_have_text('2026年11月全局指标')
    expect(screen.locator('#currentTime')).to_have_attribute('datetime', re.compile(r'^2026-12-01T'))
    editor.reload()
    editor.get_by_role('tab', name='流程与设置', exact=True).click()
    expect(control).to_have_value('2026 年 11 月')
    Path('output/playwright').mkdir(parents=True, exist_ok=True)
    editor.screenshot(path=f'output/playwright/report-month-editor-{width}.png', full_page=True)
    screen.screenshot(path=f'output/playwright/report-month-screen-{width}.png')
    control.fill('')
    control.press('Enter')
    editor.get_by_test_id('save-button').click()
    expect(editor.get_by_test_id('save-status')).to_have_text('所有修改已保存')
    expect(screen.locator('#trendHeading')).to_have_text('当月产线产量趋势图', timeout=10000)
    expect(screen.locator('#trendTotal')).to_have_text('本月累计：900（件）')
    assert client.get('/api/editor').get_json()['settings']['report_month'] is None
    assert not errors, errors
