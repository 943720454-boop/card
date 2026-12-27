# -*- coding: utf-8 -*-
"""
抖音 / 小红书 外链卡片系统（独立版，本地直接运行）
技术栈: Python + Flask + SQLite（零外部依赖，无需 MySQL 服务）
核心能力: 卡片管理 / OG卡片生成 / 访问日志 / IP黑名单 / 过期与访问上限 / 后台登录
运行: python3 app.py  ->  http://127.0.0.1:8000
后台: http://127.0.0.1:8000/admin   默认账号 admin / 123456
"""
import os
import sqlite3
import time
import hashlib
import uuid
from functools import wraps
from flask import Flask, request, session, redirect, url_for, render_template, g, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# 挂载持久化卷时，可把 DATABASE_PATH 指到卷目录；上传图片默认和数据库放在同一目录。
DB_PATH = os.environ.get('DATABASE_PATH', os.path.join(BASE_DIR, 'data.db'))
UPLOAD_FOLDER = os.environ.get(
    'UPLOAD_FOLDER',
    os.path.join(os.path.dirname(DB_PATH), 'uploads')
)
ALLOWED_IMAGE_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
# 密钥：生产环境务必通过环境变量设置
SECRET_KEY = os.environ.get('SECRET_KEY', 'card_system_secret_ylb_change_me')
ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
ADMIN_PASS = os.environ.get('ADMIN_PASS', '123456')  # 生产环境务必通过环境变量修改

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES
# Railway / 反向代理后，让 request.host_url 正确识别 https。
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

@app.template_filter('fmt_time')
def fmt_time(ts):
    try:
        return time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(int(ts)))
    except Exception:
        return ''

@app.template_filter('abs_url')
def abs_url(url):
    """把站内图片地址转成爬虫可抓取的完整 HTTPS 地址。"""
    if not url:
        return ''
    if url.startswith(('http://', 'https://')):
        return url
    return request.host_url.rstrip('/') + '/' + url.lstrip('/')

# ---------------- 数据库 ----------------
def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db

@app.teardown_appcontext
def close_db(exc):
    db = g.pop('db', None)
    if db is not None:
        db.close()

def init_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS wailian_card (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL DEFAULT '',
        subtitle TEXT NOT NULL DEFAULT '',
        desc TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT '',
        cover_img TEXT NOT NULL DEFAULT '',
        target_url TEXT NOT NULL DEFAULT '',
        button_url TEXT NOT NULL DEFAULT '',
        max_visit INTEGER NOT NULL DEFAULT 0,
        expire_time INTEGER NOT NULL DEFAULT 0,
        status INTEGER NOT NULL DEFAULT 1,
        click_count INTEGER NOT NULL DEFAULT 0,
        enable_blackip INTEGER NOT NULL DEFAULT 0,
        create_time INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS wailian_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        card_id INTEGER NOT NULL DEFAULT 0,
        ip TEXT NOT NULL DEFAULT '',
        ua TEXT,
        is_spider INTEGER NOT NULL DEFAULT 0,
        create_time INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS wailian_blackip (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ip TEXT NOT NULL UNIQUE,
        remark TEXT NOT NULL DEFAULT '',
        create_time INTEGER NOT NULL DEFAULT 0
    );
    """)
    existing_columns = {row[1] for row in db.execute("PRAGMA table_info(wailian_card)").fetchall()}
    for column, declaration in (
        ('subtitle', "TEXT NOT NULL DEFAULT ''"),
        ('note', "TEXT NOT NULL DEFAULT ''"),
        ('button_url', "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in existing_columns:
            db.execute(f"ALTER TABLE wailian_card ADD COLUMN {column} {declaration}")
    db.commit()
    db.close()

# 模块加载时自动初始化数据库（确保 WSGI/gunicorn 启动时也能建表）
init_db()

# ---------------- 工具 ----------------
def is_valid_image_bytes(data, ext):
    if ext in ('.jpg', '.jpeg'):
        return data.startswith(b'\xff\xd8\xff')
    if ext == '.png':
        return data.startswith(b'\x89PNG\r\n\x1a\n')
    if ext == '.gif':
        return data.startswith(b'GIF87a') or data.startswith(b'GIF89a')
    if ext == '.webp':
        return data[:4] == b'RIFF' and data[8:12] == b'WEBP'
    return False


def save_uploaded_image(file_storage):
    """保存后台直接选择的图片，返回可访问的站内地址。"""
    if not file_storage or not file_storage.filename:
        return '', None

    ext = os.path.splitext(file_storage.filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return '', '只支持 JPG、PNG、WEBP、GIF 格式的图片。'

    data = file_storage.read()
    if not data:
        return '', '图片文件为空，请重新选择。'
    if len(data) > MAX_UPLOAD_BYTES:
        return '', '图片不能超过 8MB，请压缩后再上传。'
    if not is_valid_image_bytes(data, ext):
        return '', '文件内容不像有效图片，请重新选择二维码图片。'

    filename = uuid.uuid4().hex + ext
    save_path = os.path.join(UPLOAD_FOLDER, filename)
    with open(save_path, 'wb') as f:
        f.write(data)
    return url_for('uploaded_file', filename=filename), None


def is_spider_ua(ua):
    ua = (ua or '').lower()
    keywords = [
        'douyinspider', 'douyin', 'bytespider', 'tiktok',
        'xhs', 'xiaohongshu', 'jinabot',
        'twitterbot', 'facebookexternalhit', 'curl', 'python-requests', 'scrapy'
    ]
    for kw in keywords:
        if kw in ua:
            return True
    return False

def need_login(f):
    @wraps(f)
    def wrapper(*a, **kw):
        if not session.get('admin'):
            return redirect(url_for('login'))
        return f(*a, **kw)
    return wrapper


def fetch_public_card(cid):
    """读取对外卡片，并统一处理状态、过期时间和访问上限。"""
    db = get_db()
    row = db.execute("SELECT * FROM wailian_card WHERE id=?", (cid,)).fetchone()
    if not row or row['status'] != 1:
        return None, ('卡片不存在或已关闭', 404)

    now = int(time.time())
    if row['expire_time'] > 0 and now > row['expire_time']:
        return None, ('链接已过期', 410)
    # 访问上限由 /?id= 入口统一计数和拦截，避免跳转到落地页后重复判断导致少一次访问。
    return row, None


def public_image_url(image_url):
    if image_url and image_url.startswith('/'):
        return request.host_url.rstrip('/') + image_url
    return image_url

# ---------------- 对外入口 ----------------
@app.route('/')
def index():
    cid = request.args.get('id', type=int)
    if not cid:
        return '参数缺失', 400
    db = get_db()
    row = db.execute("SELECT * FROM wailian_card WHERE id=?", (cid,)).fetchone()
    if not row or row['status'] != 1:
        return '卡片不存在或已关闭', 404
    now = int(time.time())
    if row['expire_time'] > 0 and now > row['expire_time']:
        return '链接已过期', 410
    if row['max_visit'] > 0 and row['click_count'] >= row['max_visit']:
        return '访问已达上限', 410

    ip = request.remote_addr or ''
    ua = request.headers.get('User-Agent', '')
    spider = 1 if is_spider_ua(ua) else 0

    if row['enable_blackip']:
        b = db.execute("SELECT id FROM wailian_blackip WHERE ip=?", (ip,)).fetchone()
        if b:
            return '访问被限制', 403

    db.execute("INSERT INTO wailian_log(card_id, ip, ua, is_spider, create_time) VALUES(?,?,?,?,?)",
               (cid, ip, ua, spider, now))
    db.commit()

    if spider:
        # 平台爬虫：返回 OG 元标签生成卡片预览
        return render_template('og.html', row=row)
    else:
        # 真实用户：计数 + 跳转目标
        db.execute("UPDATE wailian_card SET click_count=click_count+1 WHERE id=?", (cid,))
        db.commit()
        return redirect(row['target_url'])

# ---------------- 微信二维码落地页（同域名，国内访问稳定） ----------------
@app.route('/wechat')
def wechat_landing():
    return render_template('wechat.html')


@app.route('/q/<int:cid>')
def qrcode_landing(cid):
    """后台上传二维码后自动生成的简易展示页。"""
    row, error = fetch_public_card(cid)
    if error:
        return error

    image_url = public_image_url(row['cover_img'] or url_for('static', filename='qrcode.jpg'))
    button_url = (row['button_url'] or '').strip()
    return render_template('qrcode.html', row=row, image_url=image_url, button_url=button_url)


@app.route('/c/<int:cid>')
def card_landing(cid):
    """普通链接卡片的手机端 H5 落地页，用户点击按钮后再跳转。"""
    row, error = fetch_public_card(cid)
    if error:
        return error

    image_url = public_image_url(row['cover_img'])
    button_url = (row['button_url'] or '').strip()
    if not button_url and row['target_url'] and not row['target_url'].startswith('/'):
        button_url = row['target_url']
    return render_template('card.html', row=row, image_url=image_url, button_url=button_url)


@app.route('/uploads/<path:filename>')
def uploaded_file(filename):
    return send_from_directory(UPLOAD_FOLDER, filename)


@app.errorhandler(413)
def request_entity_too_large(error):
    return '图片太大了，请压缩到 8MB 以内后再上传。', 413

# ---------------- 后台登录 ----------------
@app.route('/admin/login', methods=['GET', 'POST'])
def login():
    err = None
    if request.method == 'POST':
        u = (request.form.get('username') or '').strip()
        p = request.form.get('password') or ''
        if u == ADMIN_USER and hashlib.md5(p.encode()).hexdigest() == hashlib.md5(ADMIN_PASS.encode()).hexdigest():
            session['admin'] = True
            return redirect(url_for('admin_index'))
        err = '账号或密码错误'
    return render_template('login.html', err=err)

@app.route('/admin/logout')
def logout():
    session.pop('admin', None)
    return redirect(url_for('login'))

# ---------------- 后台：卡片列表 ----------------
@app.route('/admin')
@need_login
def admin_index():
    db = get_db()
    page = max(1, request.args.get('page', 1, type=int))
    pagesize = 15
    offset = (page - 1) * pagesize
    total = db.execute("SELECT COUNT(*) c FROM wailian_card").fetchone()['c']
    list_ = db.execute("SELECT * FROM wailian_card ORDER BY id DESC LIMIT ? OFFSET ?",
                       (pagesize, offset)).fetchall()
    total_page = max(1, (total + pagesize - 1) // pagesize)
    return render_template('index.html', list_=list_, total=total, page=page,
                           total_page=total_page, site_url=request.host_url)

@app.route('/admin/del/<int:cid>')
@need_login
def admin_del(cid):
    db = get_db()
    db.execute("DELETE FROM wailian_card WHERE id=?", (cid,))
    db.execute("DELETE FROM wailian_log WHERE card_id=?", (cid,))
    db.commit()
    return redirect(url_for('admin_index'))

# ---------------- 后台：新增 / 编辑 ----------------
@app.route('/admin/edit', methods=['GET', 'POST'])
@app.route('/admin/edit/<int:cid>', methods=['GET', 'POST'])
@need_login
def admin_edit(cid=0):
    db = get_db()
    data = {'title': '', 'subtitle': '', 'desc': '', 'note': '', 'cover_img': '',
            'target_url': '', 'button_url': '', 'max_visit': 0, 'expire_time': '',
            'status': 1, 'enable_blackip': 0, 'card_type': 'qrcode'}
    if cid > 0:
        row = db.execute("SELECT * FROM wailian_card WHERE id=?", (cid,)).fetchone()
        if row:
            d = dict(row)
            d['expire_time'] = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(d['expire_time'])) if d['expire_time'] else ''
            target = d.get('target_url') or ''
            d['card_type'] = 'qrcode' if ('/q/' in target or '/wechat' in target) else 'link'
            if d['card_type'] == 'link':
                external_url = d.get('button_url') or ''
                if not external_url and target.startswith(('http://', 'https://')):
                    external_url = target
                d['button_url'] = external_url
                d['target_url'] = external_url
            data = d

    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        subtitle = (request.form.get('subtitle') or '').strip()
        desc = (request.form.get('desc') or '').strip()
        note = (request.form.get('note') or '').strip()
        card_type = request.form.get('card_type', 'qrcode')
        if card_type not in ('qrcode', 'link'):
            card_type = 'qrcode'
        button_url = (request.form.get('button_url') or '').strip()
        if button_url and not button_url.startswith(('http://', 'https://', '/')):
            button_url = 'https://' + button_url
        uploaded_url, upload_error = save_uploaded_image(request.files.get('image'))

        form_data = {
            'title': title,
            'subtitle': subtitle,
            'desc': desc,
            'note': note,
            'cover_img': (request.form.get('cover_img') or '').strip(),
            'target_url': button_url,
            'button_url': button_url,
            'max_visit': request.form.get('max_visit', 0, type=int),
            'expire_time': (request.form.get('expire_time') or '').strip(),
            'status': request.form.get('status', 1, type=int),
            'enable_blackip': request.form.get('enable_blackip', 0, type=int),
            'card_type': card_type,
        }

        if upload_error:
            data.update(form_data)
            return render_template('edit.html', data=data, cid=cid, error=upload_error)

        cover = uploaded_url or form_data['cover_img']

        if card_type == 'qrcode' and not cover:
            data.update(form_data)
            return render_template('edit.html', data=data, cid=cid,
                                   error='请先选择二维码图片，再点击保存。')
        if card_type == 'link' and not button_url:
            data.update(form_data)
            return render_template('edit.html', data=data, cid=cid,
                                   error='请填写按钮跳转地址；如果要展示二维码，请选择“二维码页面”。')

        if card_type == 'qrcode':
            if not title:
                title = '添加微信'
            if not desc:
                desc = '扫码添加，获取更多服务'
        elif not title:
            title = '跳转卡片'

        max_visit = form_data['max_visit'] or 0
        exp_str = form_data['expire_time']
        status = form_data['status']
        enable_b = form_data['enable_blackip']
        exp_ts = 0
        if exp_str:
            try:
                exp_ts = int(time.mktime(time.strptime(exp_str, '%Y-%m-%d %H:%M:%S')))
            except Exception:
                exp_ts = 0
        now = int(time.time())

        if cid > 0:
            if card_type == 'qrcode':
                target = url_for('qrcode_landing', cid=cid)
            else:
                target = url_for('card_landing', cid=cid)
            db.execute("""UPDATE wailian_card SET title=?,subtitle=?,desc=?,note=?,cover_img=?,
                          target_url=?,button_url=?,max_visit=?,expire_time=?,status=?,
                          enable_blackip=? WHERE id=?""",
                       (title, subtitle, desc, note, cover, target, button_url, max_visit,
                        exp_ts, status, enable_b, cid))
        else:
            cur = db.execute("""INSERT INTO wailian_card(title,subtitle,desc,note,cover_img,
                          target_url,button_url,max_visit,expire_time,status,
                          enable_blackip,create_time)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (title, subtitle, desc, note, cover, '', button_url, max_visit,
                        exp_ts, status, enable_b, now))
            cid = cur.lastrowid
            if card_type == 'qrcode':
                target = url_for('qrcode_landing', cid=cid)
            else:
                target = url_for('card_landing', cid=cid)
            db.execute("UPDATE wailian_card SET target_url=? WHERE id=?", (target, cid))
        db.commit()
        return redirect(url_for('admin_index'))
    return render_template('edit.html', data=data, cid=cid, error=None)

# ---------------- 后台：访问日志 ----------------
@app.route('/admin/log')
@need_login
def admin_log():
    db = get_db()
    card_id = request.args.get('card_id', 0, type=int)
    page = max(1, request.args.get('page', 1, type=int))
    pagesize = 20
    offset = (page - 1) * pagesize
    if card_id > 0:
        total = db.execute("SELECT COUNT(*) c FROM wailian_log WHERE card_id=?", (card_id,)).fetchone()['c']
        list_ = db.execute("SELECT * FROM wailian_log WHERE card_id=? ORDER BY id DESC LIMIT ? OFFSET ?",
                           (card_id, pagesize, offset)).fetchall()
    else:
        total = db.execute("SELECT COUNT(*) c FROM wailian_log").fetchone()['c']
        list_ = db.execute("SELECT * FROM wailian_log ORDER BY id DESC LIMIT ? OFFSET ?",
                           (pagesize, offset)).fetchall()
    total_page = max(1, (total + pagesize - 1) // pagesize)
    return render_template('log.html', list_=list_, total=total, page=page,
                           total_page=total_page, card_id=card_id)

# ---------------- 后台：IP 黑名单 ----------------
@app.route('/admin/blackip', methods=['GET', 'POST'])
@need_login
def admin_blackip():
    db = get_db()
    if request.method == 'POST':
        ip = (request.form.get('ip') or '').strip()
        remark = (request.form.get('remark') or '').strip()
        if ip:
            try:
                db.execute("INSERT OR IGNORE INTO wailian_blackip(ip,remark,create_time) VALUES(?,?,?)",
                           (ip, remark, int(time.time())))
                db.commit()
            except sqlite3.IntegrityError:
                pass
        return redirect(url_for('admin_blackip'))
    list_ = db.execute("SELECT * FROM wailian_blackip ORDER BY id DESC").fetchall()
    return render_template('blackip.html', list_=list_)

@app.route('/admin/blackip/del/<int:bid>')
@need_login
def admin_blackip_del(bid):
    db = get_db()
    db.execute("DELETE FROM wailian_blackip WHERE id=?", (bid,))
    db.commit()
    return redirect(url_for('admin_blackip'))

if __name__ == '__main__':
    # 确保数据库目录存在（Render 挂载持久化磁盘时需要）
    db_dir = os.path.dirname(DB_PATH)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)
    init_db()
    port = int(os.environ.get('PORT', 8000))
    print("=" * 50)
    print("抖音/小红书外链卡片系统 已启动")
    print(f"监听端口: {port}")
    print(f"数据库: {DB_PATH}")
    print("后台地址: /admin  默认账号 admin / 123456")
    print("=" * 50)
    app.run(host='0.0.0.0', port=port, debug=False)
