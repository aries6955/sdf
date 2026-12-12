import hmac
import os
import secrets
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import FastAPI, Form, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import backup, ledger, meters, payments, readings, reports, tenancy
from .billing import (
    all_periods,
    usage_chart,
    vacancy_usage,
)
from .db import connect, get_setting, init_db, set_setting
from .inputs import date_or_none, float_or_none, int_or_none, str_or_none
from .ledger import (
    ledger_query,
    ledger_view,
    margin_from,
    paid_for,
    paid_spans,
    paid_to_utility,
)
from .pages import PAGE_SIZE, flash, go, page_slice
from .pages import pager as pager_html
from .reading_index import (
    history_count,
    history_page,
    last_of_line,
    latest_meter_names,
    line_options,
    open_line_snapshots,
    open_lines,
)
from .sample import clear_all, load_sample
from .views import TYPE_NAMES, render


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="水电费管理", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)
STATIC = Path(__file__).parent / "static"
STATIC.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

# 分区 tab:同一入口下的多个页面用顶部 tab 切换
SYS_TABS = [("households", "/households", "租户"),
            ("meters", "/meters", "表管理"),
            ("init", "/init", "设置")]
DAILY_TABS = [("readings", "/readings", "抄表"),
              ("payments", "/payments", "缴费")]
LINE_LABEL_MAX_CHARS = 20

@app.middleware("http")
async def no_store_html(request: Request, call_next):
    """HTML 不缓存(改完立刻看到新界面);静态资源反过来长缓存。

    静态文件带 ETag,内容变了下一次请求自然失效,靠文件名不变也不会发错版本。
    原先这里一刀切返回 no-store,CSS 每次重拉 28KB,页面会先白一下再上色。
    """
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=604800"
        return response
    ctype = response.headers.get("content-type", "")
    if ctype.startswith("text/html"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


SESSION_COOKIE = "sdf_session"
_sessions: set[str] = set()

# 免登录路径:登录页、退出、静态资源
OPEN_PATHS = ("/login", "/logout")
OPEN_PREFIXES = ("/static/",)


def same_origin(request: Request) -> bool:
    """写操作必须来自本站页面 —— 只比主机名,不比协议。

    比协议会误伤反代:Nginx / lucky / Caddy 在 443 上终止 TLS 再转 http,
    应用看到的是 http://,浏览器发的是 https://,一律被判成跨站。
    攻击要防的是「别的域名替我提交」,主机名不同就够了,协议不携带这个信息。
    """
    origin = request.headers.get("origin")
    if not origin:
        return True          # 某些客户端不带 Origin,交给 cookie 判定
    if origin == "null":
        return False         # sandbox / file:// 之类,不该出现在正常页面里
    host = (request.headers.get("x-forwarded-host")
            or request.headers.get("host")
            or urlparse(str(request.base_url)).netloc)
    return _hostname(urlparse(origin).netloc) == _hostname(host.split(",")[0])


def _hostname(netloc: str) -> str:
    """取主机名,去掉端口与结尾的点。

    端口必须去掉:浏览器对 443 会省略默认端口(Origin 是 https://a.com),
    反代却常把 Host 转成 a.com:443,比整个 netloc 就会误判跨站。
    按主机名比也和 cookie 的作用域一致 —— cookie 本来就不分端口。
    """
    return (urlparse("//" + netloc.strip()).hostname or "").lower().rstrip(".")


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    """所有页面与提交动作统一校验登录,只放行登录页与静态资源。"""
    path = request.url.path
    if path in OPEN_PATHS or any(path.startswith(p) for p in OPEN_PREFIXES):
        return await call_next(request)
    if request.method == "POST" and not same_origin(request):
        return PlainTextResponse("跨站请求已拒绝", status_code=403)
    if request.cookies.get(SESSION_COOKIE) not in _sessions:
        return RedirectResponse("/login", status_code=303)
    return await call_next(request)


# ---------- 基础设施 ----------

def password_from_config() -> str:
    """密码只来自 SDF_PASSWORD(.env);不落文件。"""
    return os.environ.get("SDF_PASSWORD", "admin123")


# 超级密码:忘密时的恢复入口。公开镜像不给默认值 —— 未设置就没有这个入口。
SUPER_PASSWORD = os.environ.get("SDF_SUPER_PASSWORD", "")


def verify_password(given: str) -> tuple[bool, bool]:
    """返回 (是否通过, 是否为超级密码)。"""
    if SUPER_PASSWORD and hmac.compare_digest(given.encode(), SUPER_PASSWORD.encode()):
        return True, True
    return hmac.compare_digest(given.encode(), password_from_config().encode()), False


def _looks_broken(text: str) -> bool:
    """粗判文本是否在写入时就已损坏(替换符或典型 mojibake)。"""
    if not text:
        return False
    if "\ufffd" in text:
        return True
    return any("\u00c0" <= ch <= "\u00ff" for ch in text)


# ---------- 登录 ----------

@app.get("/login", response_class=HTMLResponse)
def login_page(msg: str = ""):
    return render("login.html", title="登录", msg=msg)


@app.post("/login")
def login(password: str = Form(...)):
    ok, is_super = verify_password(password)
    if not ok:
        return RedirectResponse("/login?msg=" + quote("密码不正确,请重试"), status_code=303)
    token = secrets.token_urlsafe(24)
    _sessions.add(token)
    if is_super:
        r = RedirectResponse(
            "/init?msg=" + quote("已用超级密码登录。建议立即在下方设置新密码。"),
            status_code=303,
        )
    else:
        r = RedirectResponse("/", status_code=303)
    r.set_cookie(SESSION_COOKIE, token, httponly=True, samesite="lax")
    return r


@app.get("/logout")
def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        _sessions.discard(token)
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie(SESSION_COOKIE)
    return r


# ---------- 首页 ----------

@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    with connect() as conn:
        name = get_setting(conn, "property_name", "")
        household_count = conn.execute("SELECT COUNT(*) FROM households").fetchone()[0]
        meter_count = conn.execute(
            "SELECT COUNT(*) FROM meters WHERE level='sub' AND retired_on IS NULL").fetchone()[0]
        reading_count = conn.execute(
            "SELECT COUNT(*) FROM readings WHERE kind='periodic'").fetchone()[0]
        last = conn.execute(
            "SELECT MAX(reading_date) FROM readings WHERE kind='periodic'").fetchone()[0]
        view = ledger_view(conn)
        ledger_rows = view["households"]
        open_count = len(open_lines(conn))
        periods = all_periods(conn)
        recent = periods[-5:][::-1]
        chart = usage_chart(conn, periods=periods)

    return render(
        "home.html",
        title=name or "尚未设置房产名称",
        lead="总览。当天该做哪些事、钱收了多少,一眼看完。",
        active="home",
        household_count=household_count, meter_count=meter_count,
        reading_count=reading_count, open_count=open_count, last=last,
        total_due=view["totals"]["total_due"], total_paid=view["totals"]["total_paid"],
        balance=view["totals"]["balance"],
        outstanding_total=view["totals"]["outstanding"],
        recent=recent, ledger_rows=ledger_rows, chart=chart,
        setup_done=household_count > 0 and meter_count > 0,
    )


@app.get("/init", response_class=HTMLResponse)
def init_page(request: Request, msg: str = "", ok: str = ""):
    with connect() as conn:
        name = get_setting(conn, "property_name", "")
        households = conn.execute("SELECT * FROM households ORDER BY id").fetchall()
        meters = conn.execute("SELECT * FROM meters ORDER BY id").fetchall()
        counts = {
            label: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for label, table in [("租户", "households"), ("表", "meters"),
                                 ("抄表", "readings"), ("缴费", "payments")]
        }
        bad = [x["name"] for x in households if _looks_broken(x["name"])]
        bad += [x["name"] for x in meters if _looks_broken(x["name"])]
    return render("init.html", title="系统设置",
                  lead="房产名称、登录密码、示例数据与数据清空。",
                  active="init", subtabs=SYS_TABS, subtab="init", name=name, counts=counts, bad=bad,
                  backups=backup.backups(), flash=flash(msg, ok))


@app.post("/init/sample")
def init_sample():
    with connect() as conn:
        load_sample(conn)
    return go("/init", ok="已填充示例数据,可到各页面查看")


@app.post("/init/clear")
def init_clear():
    backup.create(backup.AUTO_NAME)
    with connect() as conn:
        clear_all(conn)
    return go("/init", ok="清空前已自动备份,已清除所有数据")


@app.post("/init/backup")
def init_backup():
    try:
        name = backup.create()
    except (OSError, ValueError) as e:
        return go("/init", msg=f"备份失败:{e}")
    return go("/init", ok=f"已备份为 {name}")


@app.post("/init/restore")
def init_restore(name: str = Form(...)):
    try:
        backup.restore(name)
    except (OSError, ValueError) as e:
        return go("/init", msg=f"恢复失败:{e}")
    return go("/init", ok=f"已从 {name} 恢复;恢复之后录入的数据已被覆盖")


@app.post("/init/property")
def init_property(property_name: str = Form("")):
    with connect() as conn:
        set_setting(conn, "property_name", property_name.strip())
    return go("/init", ok="房产名称已保存")


@app.post("/init/password")
def init_password():
    """密码只认 .env:页面不再写文件,只告诉用户去哪里改。"""
    return go("/init", msg="密码在 .env 的 SDF_PASSWORD 里改,然后 docker compose up -d")


# ---------- 租户 ----------


@app.get("/households", response_class=HTMLResponse)
def households_page(request: Request, msg: str = "", ok: str = ""):
    with connect() as conn:
        names = latest_meter_names(conn)
        rows = [dict(x) for x in conn.execute("SELECT * FROM households ORDER BY id")]
        view = ledger_view(conn)
        ledgers = {x["household_id"]: x for x in view["households"]}
        line_counts = dict(conn.execute(
            "SELECT household_id, COUNT(*) FROM lines WHERE move_out_date IS NULL "
            "GROUP BY household_id").fetchall())
        meter_rows = meters.brief_list(conn)
        live: dict[int, list] = {}
        for ln in conn.execute(
            "SELECT * FROM lines WHERE move_out_date IS NULL "
            "ORDER BY household_id, id"):
            live.setdefault(ln["household_id"], []).append(dict(ln))
        out_lines, info = {}, {}
        for x in rows:
            lines_of = live.get(x["id"], [])
            out_lines[x["id"]] = [
                {**ln, "meter_name": names.get(ln["id"], "")} for ln in lines_of]
            info[x["id"]] = {
                "name": x["name"], "note": x["note"] or "",
                "start": min((ln["move_in_date"] for ln in lines_of), default=""),
                "lines": [{"label": ln["label"] or "—",
                           "meter_type": ln["meter_type"],
                           "meter": names.get(ln["id"], "—"),
                           "value": ln["move_in_value"]}
                          for ln in lines_of],
            }
    return render("households.html", title="系统设置", lead="维护租户名单,并为租户办理入住与退租。",
                  active="households", subtabs=SYS_TABS, subtab="households", rows=rows, line_counts=line_counts,
                  meters=meter_rows, info=info,
                  out_lines=out_lines, ledgers=ledgers, today=date.today().isoformat(),
                  flash=flash(msg, ok))


@app.post("/receipts/add")
def receipt_add(household_id: int = Form(...), entry_date: str = Form(...),
                amount: str = Form(...), kind: str = Form("receipt"), note: str = Form(""),
                back: str = Form("")):
    dest = back if back.startswith("/") else "/ledger"
    with connect() as conn:
        try:
            clean_kind = ledger.record_receipt(
                conn,
                household_id=household_id,
                entry_date=entry_date,
                amount=amount,
                kind=kind,
                note=note,
            )
        except ledger.LedgerRejected as e:
            return go(dest, msg=str(e))
    label = "收款" if clean_kind == "receipt" else "退款"
    return go(dest, ok=f"{label}已登记")


@app.post("/receipts/delete")
def receipt_delete(id: int = Form(...), back: str = Form("")):
    dest = back if back.startswith("/") else "/ledger"
    with connect() as conn:
        try:
            ledger.delete_receipt(conn, id)
        except ledger.LedgerRejected as e:
            return go(dest, msg=str(e))
    return go(dest, ok="已删除该收款记录,账期随之解锁")


def _seats_from_form(form, conn):
    """读出表单里勾选的表与各自的读数/单价/线名。返回 (seats, 错误文案)。"""
    seats = []
    for mid in (m for m in (int_or_none(x) for x in form.getlist("meter_ids")) if m):
        meter = conn.execute(
            "SELECT m.*, l.id AS line_id FROM meters m "
            "LEFT JOIN lines l ON l.id = m.line_id AND l.move_out_date IS NULL "
            "WHERE m.id=?", (mid,)).fetchone()
        if not meter:
            return None, "表不存在"
        try:
            parts = readings.parts_of(form, meter, f"base_{mid}")
        except readings.ReadingRejected:
            return None, f"表「{meter['name']}」需要填写入住读数"
        # 单价必填:留空会让第一次抄表按 0 计费,账单直接变成 0 元
        price = float_or_none(form.get(f"price_{mid}", ""), None)
        if price is None:
            return None, f"表「{meter['name']}」请填写租户单价"
        if price < 0:
            return None, f"表「{meter['name']}」的单价不能是负数"
        label = str(form.get(f"label_{mid}", "")).strip()
        if len(label) > LINE_LABEL_MAX_CHARS:
            return None, f"表「{meter['name']}」的线名最多 {LINE_LABEL_MAX_CHARS} 字"
        seats.append((meter, parts, price, label))
    return seats, None


@app.post("/households/add")
async def household_add(request: Request):
    """入住:一次录完该租户要用的表与每块表当日的读数。

    每块表生成一条计量线;同一类水电可选多块表,各自独立算账。
    三相表字段 base_<meter_id>_1/2/3。
    """
    form = await request.form()
    name = str(form.get("name", "")).strip()
    note = str(form.get("note", "")).strip()
    start_date = str(form.get("start_date", ""))
    if not name or not start_date:
        return go("/households", msg="名称与入住日期必填")
    start_date = date_or_none(start_date)
    if start_date is None:
        return go("/households", msg="入住日期格式不正确")

    with connect() as conn:
        seats, err = _seats_from_form(form, conn)
        if err:
            return go("/households", msg=err)
        if not seats:
            return go("/households", msg="至少要选一块分表,没有表就不产生账单")
        cur = conn.execute("INSERT INTO households(name,note) VALUES (?,?)", (name, note))
        try:
            tenancy.move_in(conn, household_id=cur.lastrowid, start_date=start_date, seats=seats)
        except readings.ReadingRejected as e:
            conn.rollback()      # 校验失败:连刚建的租户行一起撤掉,不留半个人
            return go("/households", msg=str(e))
    return go("/households", ok=f"已为「{name}」办理入住,共 {len(seats)} 条计量线")


@app.post("/households/edit")
async def household_edit(request: Request):
    """改备注,并可给在租的住户补挂新腾出来的空表。

    名称与入住日期不可改:它们已经写进每条计量线与账单。新补的表从今天起单独算。
    """
    form = await request.form()
    hh_id = int_or_none(form.get("id"))
    note = str(form.get("note", "")).strip()
    with connect() as conn:
        row = conn.execute("SELECT * FROM households WHERE id=?", (hh_id,)).fetchone()
        if not row:
            return go("/households", msg="租户不存在")
        seats, err = _seats_from_form(form, conn)
        if err:
            return go("/households", msg=err)
        conn.execute("UPDATE households SET note=? WHERE id=?", (note, hh_id))
        if seats:
            try:
                tenancy.move_in(conn, household_id=hh_id,
                                start_date=date.today().isoformat(), seats=seats)
            except readings.ReadingRejected as e:
                conn.rollback()      # 表没挂上,备注也别改
                return go("/households", msg=str(e))
    added = f",新增 {len(seats)} 条计量线" if seats else ""
    return go("/households", ok=f"租户已更新{added}")


@app.post("/households/checkout")
async def household_checkout(request: Request):
    """退租:每条开放线录终读数,当场结算该租期,然后关闭。

    结算只要求算清差异,不要求尾款已收;未收部分留在台账里继续追。
    """
    form = await request.form()
    hh_id = int_or_none(form.get("id"))
    out_date = str(form.get("move_out_date", ""))
    if not hh_id:
        return go("/households", msg="缺租户编号")
    out_date = date_or_none(out_date)
    if out_date is None:
        return go("/households", msg="请填写正确的退租日期")
    with connect() as conn:
        lines = open_lines(conn, hh_id)
        if not lines:
            return go("/households", msg="该租户没有在用的表,无需退租")
        pending = []
        for line in lines:
            lid = line["id"]
            meter = conn.execute(
                "SELECT m.* FROM meters m WHERE m.line_id=?", (lid,)).fetchone()
            try:
                parts = readings.parts_of(form, meter, f"out_{lid}")
            except readings.ReadingRejected:
                return go("/households",
                          msg=f"「{line['label'] or line['meter_type']}」需要填写退租读数")
            last = last_of_line(conn, lid)
            pending.append((line, meter["id"], parts, last["tenant_price"]))

        try:
            tenancy.check_out(conn, out_date=out_date, outs=pending)
        except readings.ReadingRejected as e:
            return go("/households", msg=str(e))
    return go("/households", ok="已退租,本租期账单已结算并关闭")


# ---------- 表管理 ----------

@app.get("/meters", response_class=HTMLResponse)
def meters_page(request: Request, edit: int = Query(0), swap: str = Query(""),
                msg: str = "", ok: str = ""):
    with connect() as conn:
        rows = meters.list_with_status(conn)
    m_names = {x["id"]: x["name"] for x in rows}
    editing = next((x for x in rows if x["id"] == edit), None)
    return render("meters.html", swap=swap, title="系统设置",
                  lead="维护水表与电表。分表的归属由入住产生,此处只读展示。",
                  active="meters", subtabs=SYS_TABS, subtab="meters", rows=rows, m_names=m_names, editing=editing,
                  today=date.today().isoformat(), flash=flash(msg, ok))


@app.post("/meters/add")
def meter_add(name: str = Form(...), meter_type: str = Form(...), level: str = Form(...),
              main_meter_id: str = Form(""), phase: str = Form("single"),
              installed_on: str = Form(""), base_value: str = Form(""),
              base_1: str = Form(""), base_2: str = Form(""), base_3: str = Form(""),
              note: str = Form("")):
    with connect() as conn:
        try:
            meters.create(
                conn,
                name=name,
                meter_type=meter_type,
                level=level,
                main_meter_id=main_meter_id,
                phase=phase,
                installed_on=installed_on,
                base_value=base_value,
                base_parts=(base_1, base_2, base_3),
                note=note,
            )
        except meters.MeterRejected as e:
            return go("/meters", msg=str(e))
    return go("/meters", ok="表已新增")


@app.post("/meters/edit")
def meter_edit(id: int = Form(...), name: str = Form(""), meter_type: str = Form(""),
               level: str = Form(""), phase: str = Form("single"),
               main_meter_id: str = Form(""), base_value: str = Form(""),
               base_1: str = Form(""), base_2: str = Form(""), base_3: str = Form(""),
               installed_on: str = Form(""), note: str = Form("")):
    with connect() as conn:
        try:
            meters.update(
                conn,
                id,
                name=name,
                meter_type=meter_type,
                level=level,
                phase=phase,
                main_meter_id=main_meter_id,
                installed_on=installed_on,
                base_value=base_value,
                base_parts=(base_1, base_2, base_3),
                note=note,
            )
        except meters.MeterRejected as e:
            return go("/meters", msg=str(e))
    return go("/meters", ok="表已更新")


@app.post("/meters/delete")
def meter_delete(id: int = Form(...)):
    with connect() as conn:
        try:
            meters.delete(conn, id)
        except meters.MeterRejected as e:
            return go("/meters", msg=str(e))
    return go("/meters", ok="空白表已删除")


@app.post("/switches/add")
async def switch_add(request: Request):
    """换表:旧表终读数 + 新表基数同一天录入。

    计量线不切断 —— 旧表终读数(switch_out)与新表基数(switch_base)记在同一条线上,
    本次账期的用量按段累加。旧表退休,新表接管该线。
    """
    form = await request.form()
    old_id, new_id = int_or_none(form.get("old_meter_id")), int_or_none(form.get("new_meter_id"))
    switch_date = str(form.get("switch_date", ""))
    note = str(form.get("note", "")).strip()
    if not old_id or not new_id:
        return go("/meters", msg="请选择新旧表")
    if old_id == new_id:
        return go("/meters", msg="旧表和新表不能是同一块表")
    switch_date = date_or_none(switch_date)
    if switch_date is None:
        return go("/meters", msg="请填写正确的换表日期")

    def _read(prefix, meter, label):
        try:
            return readings.parts_of(form, meter, prefix), None
        except readings.ReadingRejected as e:
            return None, f"{label}:{e}"

    with connect() as conn:
        old_m = tenancy.meter(conn, old_id)
        new_m = tenancy.meter(conn, new_id)
        if not old_m or not new_m:
            return go("/meters", msg="表不存在")
        old_parts, err = _read("old_final_value", old_m, "旧表终读数")
        if err:
            return go("/meters", msg=err)
        new_parts, err = _read("new_base_value", new_m, "新表基数")
        if err:
            return go("/meters", msg=err)
        is_main = old_m["level"] == "main"
        try:
            tenancy.swap_meter(conn, old_meter=old_m, new_meter=new_m,
                               switch_date=switch_date, old_parts=old_parts,
                               new_parts=new_parts, note=note)
        except readings.ReadingRejected as e:
            return go("/meters", msg=str(e))
    if is_main:
        return go("/meters", ok="已换总表,原接入的分表已改接到新表")
    return go("/meters", ok="换表已登记,账期不切断,用量将按新旧两段相加")


# ---------- 抄表 ----------

@app.get("/readings", response_class=HTMLResponse)
def readings_page(request: Request, msg: str = "", ok: str = "", edit: int = 0,
                  line_id: str = "", household_id: str = "",
                  date_from: str = "", date_to: str = "", page: int = 1):
    today = date.today().isoformat()
    hh_filter = int_or_none(household_id)
    line_filter = int_or_none(line_id)
    with connect() as conn:
        lines_sorted, by_household = open_line_snapshots(conn)
        all_lines = line_options(conn)
        hh_items = sorted({(x["household_id"], x["household_name"])
                           for x in all_lines}, key=lambda kv: kv[1])

        settled = ledger_view(conn)["by_key"]
        rows = all_periods(conn, household_id=hh_filter or None,
                           line_id=line_filter or None,
                           date_from=date_from, date_to=date_to,
                           settled=settled)
        total_usage_w = sum(r["usage"] for r in rows if r["meter_type"] == "water")
        total_usage_e = sum(r["usage"] for r in rows if r["meter_type"] == "electricity")
        total_amount = round(sum(r["amount"] for r in rows), 2)

        total = history_count(conn, household_id=hh_filter, line_id=line_filter,
                              date_from=date_from, date_to=date_to)
        page, pages, pager = pager_html(
            total, page, f"line_id={line_id}&household_id={household_id}"
                         f"&date_from={date_from}&date_to={date_to}")
        all_readings = history_page(
            conn, household_id=hh_filter, line_id=line_filter,
            date_from=date_from, date_to=date_to,
            limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE,
        )
        locked = paid_spans(conn)
        for x in all_readings:
            x["can_edit"] = readings.editable(conn, x, spans=locked)
            s = settled.get((x["line_id"], x["reading_date"]))
            x["settled"] = s["settled"] if s else False
            x["outstanding"] = s["outstanding"] if s else None
            x["amount"] = s["amount"] if s else None
    return render("readings.html", title="日常管理",
                  lead="记录各计量线的读数。抄表即当场算出该账期的应收。",
                  active="daily", subtabs=DAILY_TABS, subtab="readings",
                  lines=lines_sorted, by_household=by_household, all_lines=all_lines,
                  hh_items=hh_items,
                  rows=rows, detail=all_readings, total=total,
                  total_usage_w=total_usage_w, total_usage_e=total_usage_e,
                  total_amount=total_amount, page=page, pages=pages, pager=pager,
                  today=today, line_id=line_id, household_id=household_id,
                  date_from=date_from, date_to=date_to, edit=edit,
                  flash=flash(msg, ok))


def _reading_jobs(form) -> list[tuple[dict, str, str]]:
    """把表单拆成逐条抄表任务:{(line_id, meter_id, 字段名组, 单价), 日期, 备注}。

    新版按租户批量提交(`value_<line_id>` 或 `value_<line_id>_1..3` + `meter_<line_id>`);
    旧版单条提交(`line_id` + `meter_id` + `value`)仍然认,免得旧链接失效。
    留空的表直接跳过 —— 一次只抄其中几块是常态。
    """
    date_s = str_or_none(form.get("reading_date")) or ""
    note = str_or_none(form.get("note")) or ""
    if form.get("line_id"):
        return [({"line_id": int_or_none(form.get("line_id")),
                  "meter_id": int_or_none(form.get("meter_id")),
                  "prefix": "value",
                  "price": float_or_none(form.get("tenant_price", ""), None)}, date_s, note)]
    jobs, seen = [], set()
    for key in form:
        if not key.startswith("value_"):
            continue
        line_id = int_or_none(key[len("value_"):].partition("_")[0])
        if not line_id or line_id in seen:
            continue
        seen.add(line_id)
        prefix = f"value_{line_id}"
        # 四个字段全是空:这块表本次没抄
        if not any(str_or_none(form.get(n)) for n in readings.field_names(prefix)):
            continue
        jobs.append({"line_id": line_id,
                     "meter_id": int_or_none(form.get(f"meter_{line_id}")),
                     "prefix": prefix,
                     "price": float_or_none(form.get(f"price_{line_id}", ""), None)})
    return [(j, date_s, note) for j in jobs]


@app.post("/readings/add")
async def reading_add(request: Request):
    """抄表:按租户批量记录该户每块表的读数,各自当场算出账期应收。"""
    form = await request.form()
    jobs = [x for x in _reading_jobs(form) if x[0]["line_id"]]
    if not jobs:
        return go("/readings", msg="请选择租户并至少填写一块表的读数")
    reading_date = date_or_none(jobs[0][1])
    if reading_date is None:
        return go("/readings", msg="请填写正确的抄表日期")
    jobs = [(job, reading_date, note) for job, _d, note in jobs]
    total = 0.0
    saved = 0
    with connect() as conn:
        for job, reading_date, note in jobs:
            try:
                meter = readings.meter_on_line(conn, job["line_id"], job["meter_id"])
                parts = readings.parts_of(form, meter, job["prefix"])
                period = readings.insert(
                    conn, kind="periodic", line_id=job["line_id"],
                    meter_id=job["meter_id"], reading_date=reading_date,
                    parts=parts, price=job["price"], note=note)["period"]
            except readings.ReadingRejected as e:
                conn.rollback()   # 一张表不合格就整批不落,免得账期只填了一半
                return go("/readings", msg=f"第 {saved + 1} 块表:{e}")
            total += period["amount"] if period else 0
            saved += 1
    return go("/readings", ok=f"已保存 {saved} 块表的抄表,合计应收 {total:.2f} 元")


@app.post("/readings/edit")
async def reading_edit(request: Request):
    """改读数。已开始收款的账期锁死,须先删收款;入户读数不可改(它是租期起点)。"""
    form = await request.form()
    rid = int_or_none(form.get("id"))
    back = _readings_back(form)
    with connect() as conn:
        try:
            readings.change(conn, rid, form)
        except readings.ReadingRejected as e:
            return RedirectResponse(f"/readings?{back}&msg={quote(str(e))}", status_code=303)
    return RedirectResponse(
        f"/readings?{back}&ok={quote('读数已更新,相关账期已重算')}#r{rid}",
        status_code=303)


def _readings_back(form) -> str:
    """把列表页的筛选与页码原样带回来,改完读数不把用户踢回第一页。"""
    return "&".join(
        f"{k}={quote(str(form.get(k, '') or ''))}"
        for k in ("line_id", "household_id", "date_from", "date_to", "page"))


@app.post("/readings/delete")
def reading_delete(id: int = Form(...)):
    """撤回读数:未收款的才能撤。撤后前后两期重算,孤立的应收一并清掉。"""
    with connect() as conn:
        try:
            readings.retract(conn, id)
        except readings.ReadingRejected as e:
            return go("/readings", msg=str(e))
    return go("/readings", ok="已撤回该条抄表,相关账期已重算")


# ---------- 缴费 ----------

@app.get("/payments", response_class=HTMLResponse)
def payments_page(request: Request, msg: str = "", ok: str = "", page: int = 1,
                  meter_id: str = "", date_from: str = "", date_to: str = ""):
    mid = int_or_none(meter_id)
    with connect() as conn:
        main_meters = payments.active_main_meters(conn)
        agg = payments.summary(conn, meter_id=mid, date_from=date_from, date_to=date_to)
        page, pages, pager = pager_html(
            agg["n"], page, f"meter_id={meter_id}&date_from={date_from}&date_to={date_to}")
        rows = payments.list_page(
            conn,
            meter_id=mid,
            date_from=date_from,
            date_to=date_to,
            limit=PAGE_SIZE,
            offset=(page - 1) * PAGE_SIZE,
        )
        latest = payments.latest_context(conn, [m["id"] for m in main_meters])
        prev_reading = {k: v["reading"] for k, v in latest.items()}
        prev_parts = {k: v["parts"] for k, v in latest.items()}
        prev_price = {k: v["price"] for k, v in latest.items()}
        for m in main_meters:
            k = str(m["id"])
            if prev_reading[k] is None:
                prev_reading[k], prev_parts[k] = payments.installed_baseline(m)
        per_meter = payments.per_meter_totals(conn)
    return render("payments.html", title="日常管理",
                  lead="照水务、电力出具的账单录入:日期、总表、读数、单价、金额。",
                  active="daily", subtabs=DAILY_TABS, subtab="payments",
                  meters=main_meters, rows=rows, agg=agg,
                  page=page, pages=pages, pager=pager,
                  today=date.today().isoformat(),
                  meter_id=meter_id, date_from=date_from, date_to=date_to,
                  per_meter=per_meter, prev_reading=prev_reading,
                  prev_parts=prev_parts, prev_price=prev_price,
                  flash=flash(msg, ok))


@app.post("/payments/add")
def payment_add(meter_id: int = Form(...), payment_date: str = Form(...),
                reading_value: str = Form(""), unit_price: str = Form(""),
                reading_1: str = Form(""), reading_2: str = Form(""),
                reading_3: str = Form(""),
                amount: str = Form(...), note: str = Form("")):
    with connect() as conn:
        try:
            value = payments.record(
                conn,
                meter_id=meter_id,
                payment_date=payment_date,
                amount=amount,
                reading_value=reading_value,
                reading_parts=(reading_1, reading_2, reading_3),
                unit_price=unit_price,
                note=note,
            )
        except payments.PaymentRejected as e:
            return go("/payments", msg=str(e))
    return go("/payments", ok=f"缴费记录已保存,金额 {value:.2f} 元")


@app.post("/payments/delete")
def payment_delete(id: int = Form(...)):
    with connect() as conn:
        payments.delete(conn, id)
    return go("/payments", ok="缴费记录已删除")


# ---------- 统计 ----------

def _query_rows(conn, type: str, household_id: str, line_id: str,
                date_from: str, date_to: str) -> list[dict]:
    return all_periods(
        conn,
        meter_type=None if type == "all" else type,
        household_id=int_or_none(household_id) or None,
        line_id=int_or_none(line_id) or None,
        date_from=date_from,
        date_to=date_to,
    )


@app.get("/statistics", response_class=HTMLResponse)
def statistics_page(request: Request, type: str = Query("all"), household_id: str = Query(""),
                    line_id: str = Query(""), meter_id: str = Query(""),
                    scope: str = Query("tenant"), date_from: str = Query(""),
                    date_to: str = Query(""), page: int = Query(1)):
    payment_scope = scope == "payment"
    meter_filter = "" if type == "all" else type
    qs = (f"scope={scope}&type={type}&household_id={household_id}&line_id={line_id}"
          f"&meter_id={meter_id}&date_from={date_from}&date_to={date_to}")
    with connect() as conn:
        households = [dict(x) for x in conn.execute("SELECT id,name FROM households ORDER BY id")]
        lines = [] if payment_scope else line_options(conn)
        main_meters = payments.active_main_meters(conn)
        if payment_scope:
            mid = int_or_none(meter_id)
            paid_total = 0.0
            agg = payments.summary(conn, meter_id=mid, meter_type=meter_filter,
                                   date_from=date_from, date_to=date_to)
            page, pages, pager = pager_html(agg["n"], page, qs)
            pay_rows = payments.list_page(
                conn, meter_id=mid, meter_type=meter_filter,
                date_from=date_from, date_to=date_to,
                limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
            pay_by_type = paid_to_utility(conn, date_from, date_to)
            rows, page_rows, gaps = [], [], []
        else:
            rows = _query_rows(conn, type, household_id, line_id, date_from, date_to)
            paid_total = paid_for(conn, None if type == "all" else type, date_from, date_to)
            gaps = vacancy_usage(conn, date_from, date_to)
            page_rows, page, pages, pager = page_slice(rows, len(rows), page, qs)
            agg = {"n": len(rows), "s": 0}
            pay_rows, pay_by_type = [], {}

    total_water = sum(x["usage"] for x in rows if x["meter_type"] == "water")
    total_elec = sum(x["usage"] for x in rows if x["meter_type"] == "electricity")
    total_amount = round(sum(x["amount"] for x in rows), 2)
    total_paid = round(sum(x["paid"] for x in rows), 2)
    total_outstanding = round(sum(x["outstanding"] for x in rows), 2)
    # 应收与缴出取自同一组筛选条件(租户、计量线、账期区间),毛差才恒等
    margin_value = margin_from(total_amount, paid_total) if not payment_scope else 0
    gap_usage = sum(g["usage"] for g in gaps)

    return render("statistics.html", title="统计与查询",
                  lead="按租户、计量线、账期查询用量与费用;并对比向部门缴出与向租户收取。",
                  active="statistics", scope=scope,
                  type=type, household_id=household_id,
                  line_id=line_id, meter_id=meter_id, date_from=date_from, date_to=date_to,
                  households=households, lines=lines, main_meters=main_meters,
                  rows=rows, page_rows=page_rows,
                  page=page, pages=pages, pager=pager, qs=qs,
                  pay_rows=pay_rows, pay_count=agg["n"], pay_total=agg["s"],
                  pay_by_type=pay_by_type,
                  total_water=total_water, total_elec=total_elec,
                  total_amount=total_amount, total_paid=total_paid,
                  total_outstanding=total_outstanding,
                  paid_total=paid_total,
                  margin=margin_value,
                  gaps=gaps, gap_usage=gap_usage)


@app.get("/ledger", response_class=HTMLResponse)
def ledger_page(request: Request, msg: str = "", ok: str = "",
                household_id: str = "", type: str = "",
                status: str = "", date_from: str = "", date_to: str = "",
                page: int = 1):
    with connect() as conn:
        households = [dict(x) for x in conn.execute(
            "SELECT id, name FROM households ORDER BY id")]
        q = ledger_query(
            conn,
            household_id=int_or_none(household_id) or None,
            meter_type=type,
            status=status,
            date_from=date_from,
            date_to=date_to,
        )

    rows = q["rows"]
    qs = (f"household_id={household_id}&type={type}&status={status}"
          f"&date_from={date_from}&date_to={date_to}")
    page_rows, page, pages, pager = page_slice(rows, len(rows), page, qs)

    return render("ledger.html", title="账务管理",
                  lead="应收、已收与未收的逐期明细,以及每一笔收款流水。",
                  active="ledger", households=households, rows=rows,
                  page_rows=page_rows, page=page, pages=pages, pager=pager,
                  entries=q["entries"], net_receipts=q["net_receipts"],
                  today=date.today().isoformat(),
                  qs=qs,
                  owed=q["owed"], owed_total=q["owed_total"],
                  sum_due=q["sum_due"], sum_paid=q["sum_paid"],
                  sum_outstanding=q["sum_outstanding"],
                  household_id=household_id, type=type, status=status,
                  date_from=date_from, date_to=date_to,
                  flash=flash(msg, ok))


@app.get("/statistics/pdf")
def statistics_pdf(type: str = Query("all"), household_id: str = Query(""),
                   line_id: str = Query(""), meter_id: str = Query(""),
                   scope: str = Query("tenant"), date_from: str = Query(""),
                   date_to: str = Query("")):
    meter_filter = "" if type == "all" else type
    with connect() as conn:
        if scope == "payment":
            rows = payments.list_page(
                conn, meter_id=int_or_none(meter_id) or None, meter_type=meter_filter,
                date_from=date_from, date_to=date_to)
            for x in rows:
                x["type_name"] = TYPE_NAMES.get(x["meter_type"], "")
            data, filename = reports.payment_report(rows), "payments.pdf"
        else:
            rows = _query_rows(conn, type, household_id, line_id, date_from, date_to)
            data, filename = reports.period_report(rows), "bills.pdf"
    return Response(data, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})
