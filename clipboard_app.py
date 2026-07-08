"""
剪贴板管家 (Clipboard Keeper)
==============================
自动监控系统剪贴板，记录文本和图片的复制历史。
所有数据纯本地存储，隐私安全，一个月的记忆随搜随到。

为什么选择这个架构：
- 轮询而非 Hook：简单可靠，500ms 延迟用户无感知，不依赖平台特定 API
- SQLite 而非文件存储：支持索引加速搜索、事务保证一致性、单文件零配置
- Flask 内嵌服务器：轻量，只监听 127.0.0.1，不暴露到网络
- 监控线程 + Web 服务分离：互不阻塞，监控挂了不影响查看历史
- 单文件架构：降低新手认知负担，所有后端逻辑一目了然

用法：
    python clipboard_app.py                    # 启动（默认端口 8742）
    python clipboard_app.py --port 9999        # 自定义端口
    python clipboard_app.py --no-browser       # 不自动打开浏览器
    python clipboard_app.py --interval 1000    # 自定义轮询间隔（毫秒）
"""

import sys
import os
import io
import re
import json
import hashlib
import threading
import time
import webbrowser
import argparse
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple, Dict, Any, List

# ============================================================================
# 依赖检查 —— 友好的错误提示
# ============================================================================
MISSING = []
try:
    from flask import Flask, request, jsonify, send_file, send_from_directory, Response
except ImportError:
    MISSING.append("flask")
try:
    import pyperclip
except ImportError:
    MISSING.append("pyperclip")
try:
    from PIL import Image, ImageGrab
except ImportError:
    MISSING.append("Pillow")

if MISSING:
    print(f"❌ 缺少依赖：{', '.join(MISSING)}")
    print(f"💡 运行以下命令安装：pip install {' '.join(MISSING)}")
    sys.exit(1)

import sqlite3
import queue

# pystray 是可选的 —— 没有装也能正常运行，只是少了系统托盘图标
try:
    import pystray
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

# pywebview 是可选的 —— 原生桌面窗口（替代浏览器打开）
# 为什么用 pywebview：用系统自带 Edge WebView2 渲染 HTML，体积 ~5MB，
# 比 PyQt5(~200MB) 和 Electron(~200MB) 轻 40 倍，且原生支持置顶+无边框
try:
    import webview
    HAS_WEBVIEW = True
except ImportError:
    HAS_WEBVIEW = False

# ============================================================================
# Windows 控制台编码修复
#   为什么需要这个：Windows 的 cmd.exe 默认用 GBK 编码，无法显示 emoji，
#   会导致 print() 抛出 UnicodeEncodeError。重配置为 UTF-8 即可正常打印。
# ============================================================================
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ============================================================================
# 配置常量
# ============================================================================

# 数据目录：为什么放项目根目录而非临时目录？
#   用户能直观看到数据在哪，方便备份；换电脑时直接拷贝整个目录即可迁移
BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "clipboard_data"
DB_PATH = DATA_DIR / "clipboard.db"
IMAGES_DIR = DATA_DIR / "images"
THUMBS_DIR = DATA_DIR / "images" / "thumbnails"

POLL_INTERVAL_MS = 500     # 轮询间隔（毫秒）
RETENTION_DAYS = 30        # 数据保留天数
DEFAULT_PORT = 8742        # 默认监听端口
THUMBNAIL_WIDTH = 200      # 缩略图宽度（像素）

# SSE（Server-Sent Events）实时推送 —— 零延迟刷新
# 为什么用 SSE 而非轮询：轮询有间隔延迟，SSE 在后端检测到新内容时即时推送
_sse_clients = []
_sse_lock = threading.Lock()

def _notify_sse():
    """通知所有连接的 SSE 客户端刷新数据（线程安全）"""
    with _sse_lock:
        dead = []
        for q in _sse_clients:
            try:
                q.put_nowait("update")
            except Exception:
                dead.append(q)
        for q in dead:
            _sse_clients.remove(q)

# 全局退出标志 — 托盘退出时设为 True，closing 事件检查此标志决定是隐藏还是真退出
_app_exiting = False
# 窗口可见状态 — 托盘菜单切换显示/隐藏时用
# 为什么加锁：主线程（on_closing）和托盘线程（on_show_hide）会同时读写这个变量
_window_visible = True
_window_visible_lock = threading.Lock()


# ============================================================================
# WindowApi —— pywebview JS→Python 桥接
#   为什么用类：pywebview 的 js_api 必须是对象实例，不能是模块函数
# ============================================================================

class WindowApi:
    """暴露给前端 JS 的 API。前端通过 window.pywebview.api.minimize() 等调用。"""
    def __init__(self):
        self._window = None

    def set_window(self, window):
        self._window = window

    def minimize(self):
        if self._window:
            self._window.minimize()

    def hide(self):
        """关闭窗口 → 隐藏到托盘，不是退出"""
        global _window_visible
        if self._window:
            self._window.hide()
            with _window_visible_lock:
                _window_visible = False

    def toggle_ontop(self):
        """切换窗口置顶状态"""
        if self._window:
            self._window.on_top = not self._window.on_top


# ============================================================================
# Database —— 持久化层
# ============================================================================

class Database:
    """SQLite 数据库管理。

    为什么不用 ORM（如 SQLAlchemy）：项目只有一张表、几个简单查询，
    引入 ORM 徒增复杂度。手写 SQL 更透明，新手更容易理解数据流。
    """

    def __init__(self):
        # 确保数据目录存在（mkdir -p 等效）
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        IMAGES_DIR.mkdir(parents=True, exist_ok=True)
        THUMBS_DIR.mkdir(parents=True, exist_ok=True)

        # check_same_thread=False：允许监控线程写入 + Flask 线程读取
        self.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # WAL 模式允许读写并发，不会出现 "database is locked"
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.Lock()  # 写操作互斥锁
        self._init_table()

    def _init_table(self):
        """建表 —— 只建不删，已有数据不会丢失"""
        with self._lock:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    type TEXT NOT NULL CHECK(type IN ('text','image','link','code')),
                    content TEXT,
                    image_path TEXT,
                    thumb_path TEXT,
                    content_hash TEXT NOT NULL,
                    char_count INTEGER DEFAULT 0,
                    image_size INTEGER DEFAULT 0,
                    copy_count INTEGER DEFAULT 1,
                    is_favorite INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_hash ON items(content_hash);
                CREATE INDEX IF NOT EXISTS idx_created ON items(created_at);
                CREATE INDEX IF NOT EXISTS idx_type ON items(type);
                CREATE INDEX IF NOT EXISTS idx_favorite ON items(is_favorite);
            """)
            self.conn.commit()

    def add_item(self, item_type: str, content: str = "",
                 image_path: str = "", thumb_path: str = "",
                 char_count: int = 0, image_size: int = 0,
                 content_hash: str = "") -> Optional[int]:
        """插入新记录，内置去重。

        去重策略：只有「连续」复制相同内容才合并。
        如果用户复制了 A→B→A，中间的 B 说明确实用了不同内容，
        第二次 A 保留为新记录，而不是合并到第一次。
        """
        with self._lock:
            # 查最近一条同 hash 的记录
            row = self.conn.execute(
                "SELECT id, copy_count FROM items WHERE content_hash = ? ORDER BY created_at DESC LIMIT 1",
                (content_hash,)
            ).fetchone()

            # 找到且是最近一条 → 连续重复，更新时间戳+计数
            if row:
                last = self.conn.execute(
                    "SELECT content_hash FROM items ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if last and last["content_hash"] == content_hash:
                    self.conn.execute(
                        "UPDATE items SET created_at = CURRENT_TIMESTAMP, copy_count = copy_count + 1 WHERE id = ?",
                        (row["id"],)
                    )
                    self.conn.commit()
                    return row["id"]

            # 新内容 → 插入
            cursor = self.conn.execute(
                """INSERT INTO items (type, content, image_path, thumb_path, content_hash, char_count, image_size)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (item_type, content, image_path, thumb_path, content_hash, char_count, image_size)
            )
            self.conn.commit()
            return cursor.lastrowid

    def get_items(self, page: int = 1, per_page: int = 50,
                  search: str = "", type_filter: str = "",
                  date_from: str = "", date_to: str = "") -> Tuple[List[Dict], int]:
        """分页查询记录列表。

        为什么用 LIKE 而非 FTS5：月均 1500 条记录，LIKE 已经够快（<10ms），
        FTS5 需要额外的虚拟表维护，得不偿失。
        """
        conditions = []
        params = []
        if search:
            conditions.append("content LIKE ?")
            params.append(f"%{search}%")
        if type_filter:
            conditions.append("type = ?")
            params.append(type_filter)
        if date_from:
            conditions.append("date(created_at) >= ?")
            params.append(date_from)
        if date_to:
            conditions.append("date(created_at) <= ?")
            params.append(date_to)

        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""

        total = self.conn.execute(f"SELECT COUNT(*) as cnt FROM items {where}", params).fetchone()["cnt"]
        offset = (page - 1) * per_page
        rows = self.conn.execute(
            # 为什么 is_favorite 排第一：置顶记录永远显示在最前面，不受时间排序影响
            f"SELECT * FROM items {where} ORDER BY is_favorite DESC, created_at DESC LIMIT ? OFFSET ?",
            params + [per_page, offset]
        ).fetchall()

        items = [_serialize(r) for r in rows]
        return items, total

    def get_item(self, item_id: int) -> Optional[Dict]:
        """单条记录"""
        row = self.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return _serialize(row) if row else None

    def delete_item(self, item_id: int) -> bool:
        """删除记录，同时清理关联的图片文件（防止磁盘垃圾堆积）"""
        row = self.conn.execute("SELECT image_path, thumb_path FROM items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            return False
        with self._lock:
            for f in [row["image_path"], row["thumb_path"]]:
                if f and os.path.exists(f):
                    try:
                        os.remove(f)
                    except OSError:
                        pass
            self.conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
            self.conn.commit()
        return True

    def toggle_favorite(self, item_id: int) -> Optional[bool]:
        """切换收藏状态，返回新状态"""
        row = self.conn.execute("SELECT is_favorite FROM items WHERE id = ?", (item_id,)).fetchone()
        if not row:
            return None
        new = 0 if row["is_favorite"] else 1
        with self._lock:
            self.conn.execute("UPDATE items SET is_favorite = ? WHERE id = ?", (new, item_id))
            self.conn.commit()
        return bool(new)

    def get_stats(self, days: int = 7) -> Dict:
        """统计面板数据：总条数、类型分布、每日趋势。

        为什么单独查询而非合并到 get_items：
          统计数据和列表数据生命周期不同（统计可缓存、列表实时），
          分开让前端按需加载，减少单次请求体积。
        """
        total = self.conn.execute("SELECT COUNT(*) as cnt FROM items").fetchone()["cnt"]
        week_total = self.conn.execute(
            "SELECT COUNT(*) as cnt FROM items WHERE created_at >= datetime('now', ?)",
            (f'-{days} days',)
        ).fetchone()["cnt"]

        # 类型分布
        type_dist = {}
        for row in self.conn.execute(
            "SELECT type, COUNT(*) as cnt FROM items GROUP BY type"
        ).fetchall():
            type_dist[row["type"]] = row["cnt"]

        # 每日趋势（最近 N 天，按天分组）
        daily = {}
        for row in self.conn.execute(
            """SELECT date(created_at) as day, COUNT(*) as cnt
               FROM items WHERE created_at >= datetime('now', ?)
               GROUP BY day ORDER BY day""",
            (f'-{days} days',)
        ).fetchall():
            daily[row["day"]] = row["cnt"]

        return {
            "total": total,
            "week_total": week_total,
            "type_distribution": type_dist,
            "daily_trend": daily,
        }

    def get_storage_info(self) -> Dict:
        """存储用量：数据库大小 + 图片占用空间"""
        db_size = os.path.getsize(str(DB_PATH)) if DB_PATH.exists() else 0

        img_size = 0
        img_count = 0
        if IMAGES_DIR.exists():
            for f in IMAGES_DIR.rglob("*"):
                if f.is_file() and f.parent.name != "thumbnails":
                    img_size += f.stat().st_size
                    img_count += 1

        thumb_size = 0
        if THUMBS_DIR.exists():
            for f in THUMBS_DIR.rglob("*"):
                if f.is_file():
                    thumb_size += f.stat().st_size

        return {
            "db_size": db_size,
            "db_size_mb": round(db_size / 1024 / 1024, 2),
            "image_count": img_count,
            "image_size": img_size,
            "image_size_mb": round(img_size / 1024 / 1024, 2),
            "thumb_size_mb": round(thumb_size / 1024 / 1024, 2),
            "total_mb": round((db_size + img_size + thumb_size) / 1024 / 1024, 2),
        }

    def cleanup_old(self, days: int = RETENTION_DAYS) -> int:
        """清理过期记录。

        为什么收藏不过期：用户标星的内容说明有长期价值，不应该被自动删除。
        """
        with self._lock:
            # 先查要清理的图片路径
            rows = self.conn.execute(
                "SELECT image_path, thumb_path FROM items WHERE created_at < datetime('now', ?) AND is_favorite = 0",
                (f'-{days} days',)
            ).fetchall()
            for r in rows:
                for f in [r["image_path"], r["thumb_path"]]:
                    if f and os.path.exists(f):
                        try:
                            os.remove(f)
                        except OSError:
                            pass

            cursor = self.conn.execute(
                "DELETE FROM items WHERE created_at < datetime('now', ?) AND is_favorite = 0",
                (f'-{days} days',)
            )
            self.conn.commit()
            return cursor.rowcount


# 本地时区偏移（中国 UTC+8）
# 为什么硬编码：国内用户占绝大多数，自动检测时区引入 pytz 太重
LOCAL_TZ_OFFSET = timedelta(hours=8)


def _serialize(row) -> Dict:
    """将 SQLite Row 转为可 JSON 化的 dict，并追加图片 URL。

    为什么做时区转换：SQLite 的 CURRENT_TIMESTAMP 返回 UTC 时间，
    不转换的话用户看到的复制时间会差 8 小时。
    """
    d = dict(row)
    # UTC → 本地时间（中国 UTC+8）
    if d.get("created_at"):
        try:
            utc_time = datetime.strptime(d["created_at"], "%Y-%m-%d %H:%M:%S")
            local_time = utc_time + LOCAL_TZ_OFFSET
            d["created_at"] = local_time.strftime("%Y-%m-%d %H:%M:%S")
        except (ValueError, TypeError):
            pass  # 格式异常时保持原值，避免崩溃
    if d.get("thumb_path"):
        d["thumb_url"] = f"/api/images/{Path(d['thumb_path']).name}"
    if d.get("image_path"):
        d["image_url"] = f"/api/images/{Path(d['image_path']).name}"
    return d


# ============================================================================
# ClipboardMonitor —— 剪贴板监控线程
# ============================================================================

class ClipboardMonitor:
    """后台轮询剪贴板，检测变化后写入数据库。

    为什么用轮询而非 Hook：Windows 剪贴板 Hook 需要消息循环 + C 扩展，
    复杂度高、容易内存泄漏。500ms 轮询的 CPU 占用可忽略不计（<0.1%），
    且跨平台兼容性好。
    """

    def __init__(self, db: Database, interval_ms: int = POLL_INTERVAL_MS):
        self.db = db
        self.interval = interval_ms / 1000.0
        self._thread: Optional[threading.Thread] = None
        self._running = False
        self._last_text_hash = ""   # 上一次文本 hash，避免重复处理同一内容
        self._last_image_hash = ""  # 上一次图片 hash

    def start(self):
        """启动监控线程（守护模式：主进程退出时自动结束）"""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ClipboardMonitor")
        self._thread.start()
        print(f"👁️  剪贴板监控已启动（每 {POLL_INTERVAL_MS}ms 轮询）")

    def stop(self):
        """停止监控"""
        self._running = False
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self):
        """监控主循环"""
        while self._running:
            try:
                self._poll()
            except Exception as e:
                # 为什么捕获所有异常：监控线程绝不能挂，
                # 单次轮询失败（如剪贴板被锁）不应影响后续轮询
                print(f"⚠️  轮询异常：{e}")
            time.sleep(self.interval)

    def _poll(self):
        """单次轮询：检测文本和图片"""
        # 1. 检测文本
        try:
            text = pyperclip.paste()
            if text and text.strip():
                text_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
                if text_hash != self._last_text_hash:
                    self._last_text_hash = text_hash
                    self._last_image_hash = ""  # 新文本出现，重置图片 hash
                    item_type = self._detect_type(text)
                    self.db.add_item(
                        item_type=item_type,
                        content=text,
                        content_hash=text_hash,
                        char_count=len(text),
                    )
                    _notify_sse()  # 通知前端有新内容
                    # 定期清理
                    self._maybe_cleanup()
                    return  # 文本优先，有文本就不检查图片
        except Exception:
            pass  # pyperclip 偶尔会因剪贴板格式问题抛异常

        # 2. 检测图片
        try:
            img = ImageGrab.grabclipboard()
            if img and isinstance(img, Image.Image):
                # 将图片转为字节流计算 hash
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                img_bytes = buf.getvalue()
                img_hash = hashlib.sha256(img_bytes).hexdigest()

                if img_hash != self._last_image_hash:
                    self._last_image_hash = img_hash
                    self._last_text_hash = ""
                    # 保存图片
                    ts = int(time.time() * 1000)
                    filename = f"{ts}_{img_hash[:8]}.png"
                    img_path = IMAGES_DIR / filename
                    img.save(str(img_path), format="PNG")

                    # 生成缩略图
                    thumb_filename = f"thumb_{filename}"
                    thumb_path = THUMBS_DIR / thumb_filename
                    thumb = img.copy()
                    thumb.thumbnail((THUMBNAIL_WIDTH, THUMBNAIL_WIDTH * 2), Image.LANCZOS)
                    # 如果缩略图高度远超宽度，再裁剪一下
                    if thumb.height > THUMBNAIL_WIDTH * 1.5:
                        thumb = thumb.crop((0, 0, thumb.width, int(THUMBNAIL_WIDTH * 1.5)))
                    thumb.save(str(thumb_path), format="PNG")

                    self.db.add_item(
                        item_type="image",
                        image_path=str(img_path),
                        thumb_path=str(thumb_path),
                        content_hash=img_hash,
                        image_size=len(img_bytes),
                    )
                    _notify_sse()  # 通知前端有新内容
                    self._maybe_cleanup()
        except Exception:
            pass

    def _detect_type(self, text: str) -> str:
        """判断文本类型。

        识别顺序为什么是 URL → Code → Text：
          代码片段可能包含 URL 字符串，但 URL 识别更明确（以协议头开始），
          所以先匹配 URL。代码识别靠特征密度，放在倒数第二步作为兜底。
        """
        # URL 检测：以协议头开始的完整链接
        if re.match(r'^https?://\S+\.\S+', text.strip()):
            return "link"

        # 代码特征检测：多行 + 缩进 + 常见关键字
        lines = text.split("\n")
        if len(lines) >= 3:
            code_indicators = 0
            for line in lines:
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or stripped.startswith("//"):
                    continue
                # 常见代码特征
                if re.search(r'^\s*(def |class |function |import |from |const |let |var |if |for |while |return |export |require |public |private |static )', line):
                    code_indicators += 1
                if re.search(r'[{}();]$', stripped):
                    code_indicators += 0.5
            # 如果超过 30% 的行有代码特征 → 判定为代码
            meaningful = [l for l in lines if l.strip() and not l.strip().startswith("#")]
            if meaningful and code_indicators / len(meaningful) >= 0.3:
                return "code"

        return "text"

    _cleanup_counter = 0

    def _maybe_cleanup(self):
        """每 50 次插入触发一次过期清理（避免每次插入都扫全表）"""
        self._cleanup_counter += 1
        if self._cleanup_counter >= 50:
            deleted = self.db.cleanup_old()
            if deleted > 0:
                print(f"🧹 自动清理了 {deleted} 条过期记录")
            self._cleanup_counter = 0


# ============================================================================
# Flask 应用 & API 路由
# ============================================================================

def create_app(db: Database, ui_path: Path) -> Flask:
    """创建 Flask 应用，定义所有 API 路由。

    为什么所有路由返回 JSON：前后端分离，前端用 fetch 调用 API，
    后端不处理任何 HTML 渲染，职责单一。
    """
    app = Flask(__name__, static_folder=None)
    # 为什么关闭 JSON 排序：保持字段顺序（如 id, type, content...），方便调试
    app.json.sort_keys = False

    # ─── 静态页面 ───
    @app.route("/")
    def index():
        """返回前端 UI 页面"""
        return send_file(str(ui_path))

    # ─── 列表查询 ───
    @app.route("/api/items")
    def api_items():
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 50, type=int)
        search = request.args.get("search", "").strip()
        type_filter = request.args.get("type", "").strip()
        date_from = request.args.get("date_from", "").strip()
        date_to = request.args.get("date_to", "").strip()

        # 限制单页最大条数，防止恶意请求撑爆内存
        per_page = min(per_page, 200)

        items, total = db.get_items(page, per_page, search, type_filter, date_from, date_to)
        return jsonify({
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "total_pages": max(1, (total + per_page - 1) // per_page),
        })

    # ─── 单条查询 ───
    @app.route("/api/items/<int:item_id>")
    def api_item(item_id):
        item = db.get_item(item_id)
        if not item:
            return jsonify({"error": "记录不存在"}), 404
        return jsonify(item)

    # ─── 回拷到剪贴板 ───
    @app.route("/api/items/<int:item_id>/copy", methods=["POST"])
    def api_copy(item_id):
        item = db.get_item(item_id)
        if not item:
            return jsonify({"error": "记录不存在"}), 404
        try:
            if item["type"] == "image" and item.get("image_path"):
                # 图片回拷：用 Pillow 读取图片 → 转 Bitmap → 放入剪贴板
                img = Image.open(item["image_path"])
                # 转为适合 Windows 剪贴板的格式
                from io import BytesIO
                output = BytesIO()
                img.convert("RGB").save(output, format="BMP")
                # Windows 需要特定格式，使用 win32clipboard 或简单方式
                # 这里用 ImageGrab 的反向操作：先保存临时 BMP 再通过系统方式
                # 简化方案：将图片路径放入剪贴板（用户可粘贴到文件管理器）
                pyperclip.copy(item["image_path"])
                return jsonify({"ok": True, "msg": "图片路径已复制到剪贴板"})
            elif item.get("content"):
                pyperclip.copy(item["content"])
                return jsonify({"ok": True, "msg": "已复制到剪贴板"})
            else:
                return jsonify({"error": "无可复制内容"}), 400
        except Exception as e:
            return jsonify({"error": f"复制失败：{e}"}), 500

    # ─── 切换收藏 ───
    @app.route("/api/items/<int:item_id>/favorite", methods=["POST"])
    def api_favorite(item_id):
        result = db.toggle_favorite(item_id)
        if result is None:
            return jsonify({"error": "记录不存在"}), 404
        return jsonify({"ok": True, "is_favorite": result})

    # ─── 删除记录 ───
    @app.route("/api/items/<int:item_id>", methods=["DELETE"])
    def api_delete(item_id):
        ok = db.delete_item(item_id)
        if not ok:
            return jsonify({"error": "记录不存在"}), 404
        return jsonify({"ok": True})

    # ─── 统计 ───
    @app.route("/api/stats")
    def api_stats():
        days = request.args.get("days", 7, type=int)
        return jsonify(db.get_stats(days))

    # ─── 存储信息 ───
    @app.route("/api/storage")
    def api_storage():
        return jsonify(db.get_storage_info())

    # ─── 导出 ───
    @app.route("/api/export")
    def api_export():
        fmt = request.args.get("format", "txt").lower()
        items, _ = db.get_items(per_page=99999)  # 导出全量

        if fmt == "json":
            return jsonify({"exported_at": datetime.now().isoformat(), "count": len(items), "items": items})

        # 构建文本输出
        lines = []
        lines.append(f"📋 剪贴板管家 — 导出报告")
        lines.append(f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        lines.append(f"记录数量：{len(items)} 条")
        lines.append("=" * 50)
        lines.append("")

        current_date = ""
        for item in items:
            item_date = item["created_at"][:10] if item.get("created_at") else ""
            if item_date != current_date:
                current_date = item_date
                lines.append(f"\n{'─' * 40}")
                lines.append(f"📅 {current_date}")
                lines.append(f"{'─' * 40}")

            type_icon = {"text": "📝", "image": "🖼️", "link": "🔗", "code": "💻"}.get(item.get("type"), "❓")
            time_str = item["created_at"][11:16] if item.get("created_at") else ""

            if fmt == "md":
                lines.append(f"\n### {type_icon} {time_str}")
                if item.get("content"):
                    lines.append(f"\n```\n{item['content'][:500]}\n```\n")
                elif item.get("image_path"):
                    lines.append(f"\n> 图片：{Path(item['image_path']).name}\n")
            else:
                lines.append(f"\n{type_icon} [{time_str}]")
                if item.get("content"):
                    lines.append(item["content"][:500])
                elif item.get("image_path"):
                    lines.append(f"[图片文件: {Path(item['image_path']).name}]")

            if item.get("copy_count", 1) > 1:
                lines.append(f"（连续复制 {item['copy_count']} 次）")

        text = "\n".join(lines)
        return text, 200, {"Content-Type": "text/plain; charset=utf-8"}

    # ─── 图片文件服务 ───
    @app.route("/api/images/<filename>")
    def api_image(filename):
        """提供图片文件访问。为什么限制目录：防止 ../../../etc/passwd 路径遍历攻击"""
        # 安全检查：文件名不能包含路径分隔符
        if ".." in filename or "/" in filename or "\\" in filename:
            return jsonify({"error": "非法文件路径"}), 400
        # 优先在缩略图目录找，再在原图目录找
        for d in [THUMBS_DIR, IMAGES_DIR]:
            fp = d / filename
            if fp.exists():
                return send_file(str(fp))
        return jsonify({"error": "文件不存在"}), 404

    # ─── SSE 实时推送 —— 后端检测到新内容时即时通知前端 ───
    @app.route("/api/events")
    def api_events():
        def stream():
            q = queue.Queue()
            with _sse_lock:
                _sse_clients.append(q)
            try:
                # 首次连接立即发送一条，让前端知道连接成功
                yield "data: connected\n\n"
                while True:
                    q.get()  # 阻塞等待新数据通知
                    yield "data: update\n\n"
            except GeneratorExit:
                with _sse_lock:
                    if q in _sse_clients:
                        _sse_clients.remove(q)
        return Response(stream(), mimetype="text/event-stream")

    return app


# ============================================================================
# 系统托盘
# ============================================================================

def _create_tray_icon():
    """用 PIL 生成一个简单的托盘图标（绿色圆角方块 + 白色竖条，模拟剪贴板）。

    为什么不从文件加载图标：避免额外的资源文件依赖，
    程序化生成保证图标始终存在，且可以适配不同 DPI。
    """
    from PIL import Image, ImageDraw
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # 圆角矩形背景
    draw.rounded_rectangle([4, 8, 60, 56], radius=10, fill="#22C55E")
    # 白色横线模拟剪贴板文字行
    for y_offset in [18, 28, 38]:
        draw.rounded_rectangle([14, y_offset, 50, y_offset + 4], radius=2, fill="#FFFFFF")
    return img


def _get_screen_position(win_w: int = 520, win_h: int = 350) -> Tuple[int, int]:
    """计算窗口默认位置：屏幕右侧、垂直居中。

    为什么放右侧：剪贴板面板是辅助工具，放右侧不遮挡主工作区。
    """
    try:
        import ctypes
        user32 = ctypes.windll.user32
        sw = user32.GetSystemMetrics(0)  # 屏幕宽度
        sh = user32.GetSystemMetrics(1)  # 屏幕高度
    except Exception:
        # 降级：无法获取屏幕尺寸时用常见分辨率
        sw, sh = 1920, 1080
    x = sw - win_w - 20  # 右侧留 20px 边距
    y = 20  # 顶部留 20px 边距
    return x, y


def _create_window(port: int, api: WindowApi, on_top: bool = False):
    """创建 pywebview 无边框原生桌面窗口（Liquid Glass 风格）。

    为什么 frameless=True：去掉 Windows 原生标题栏，前端自绘 macOS 风格标题栏，
    实现 Liquid Glass 的全窗口融合效果。
    为什么不用 easy_drag：easy_drag 让整个窗口区域可拖拽，会破坏按钮点击和文本选择。
    改为前端 CSS -webkit-app-region: drag 只在标题栏区域开启拖拽。
    """
    x, y = _get_screen_position()

    window = webview.create_window(
        title="剪贴板管家",
        url=f"http://127.0.0.1:{port}",
        width=520,
        height=350,
        x=x,
        y=y,
        min_size=(360, 250),
        resizable=True,
        frameless=True,
        shadow=True,
        on_top=on_top,
        js_api=api,
    )

    # 关闭按钮 → 隐藏到托盘（非退出）
    def on_closing():
        global _app_exiting
        if not _app_exiting:
            window.hide()
            global _window_visible
            with _window_visible_lock:
                _window_visible = False
            return False  # 阻止窗口销毁
        return True  # 真退出

    window.events.closing += on_closing
    api.set_window(window)
    return window


def _run_tray(port, monitor, window=None):
    """系统托盘（守护线程）。"""
    if not HAS_TRAY:
        return

    def on_show_hide():
        """切换窗口显示/隐藏"""
        global _window_visible
        if not window:
            return
        try:
            with _window_visible_lock:
                if _window_visible:
                    window.hide()
                    _window_visible = False
                else:
                    window.show()
                    _window_visible = True
        except Exception:
            pass

    def on_toggle_ontop():
        """切换置顶状态"""
        if window:
            try:
                window.on_top = not window.on_top
            except Exception:
                pass

    def on_exit(icon):
        global _app_exiting
        _app_exiting = True
        monitor.stop()
        icon.stop()
        if window:
            window.destroy()
        else:
            os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("显示/隐藏窗口", lambda: on_show_hide(), default=True),
        pystray.MenuItem(
            "置顶窗口",
            lambda: on_toggle_ontop(),
            checked=lambda item: window.on_top if window else False,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("退出", on_exit),
    )

    icon = pystray.Icon("clipboard_keeper", _create_tray_icon(), "剪贴板管家", menu)
    icon.run()


# ============================================================================
# 主入口
# ============================================================================

def main():
    parser = argparse.ArgumentParser(description="剪贴板管家")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-tray", action="store_true")
    parser.add_argument("--interval", type=int, default=POLL_INTERVAL_MS)
    parser.add_argument("--retention", type=int, default=RETENTION_DAYS)
    parser.add_argument("--ontop", action="store_true", help="启动时窗口置顶悬浮")
    args = parser.parse_args()

    print("=" * 50)
    print("  剪贴板管家  v4.2")
    print("=" * 50)
    print(f"  数据目录：{DATA_DIR}")
    print(f"  Web 面板：http://127.0.0.1:{args.port}")
    print("=" * 50)

    db = Database()
    db.cleanup_old(args.retention)

    monitor = ClipboardMonitor(db, args.interval)
    monitor.start()

    ui_path = BASE_DIR / "clipboard_ui.html"
    if not ui_path.exists():
        print(f"找不到 UI 文件：{ui_path}")
        monitor.stop()
        sys.exit(1)

    app = create_app(db, ui_path)

    # ─── pywebview 原生窗口模式 ───
    if HAS_WEBVIEW:
        # Flask 在守护线程
        threading.Thread(
            target=app.run,
            kwargs={"host": "127.0.0.1", "port": args.port, "debug": False, "use_reloader": False},
            daemon=True,
        ).start()
        time.sleep(0.5)

        # 创建 JS Bridge（必须在 create_window 之前，因为 pywebview 要求 js_api 参数）
        api = WindowApi()

        # 原生无边框窗口
        window = _create_window(args.port, api, on_top=args.ontop)

        # 系统托盘（守护线程，传入窗口引用以支持显示/隐藏/置顶）
        if HAS_TRAY and not args.no_tray:
            threading.Thread(
                target=_run_tray,
                args=(args.port, monitor, window),
                daemon=True,
            ).start()

        webview.start()  # 阻塞直到窗口关闭

        monitor.stop()
        db.conn.close()
        print("已退出")

    # ─── 降级：浏览器模式 ───
    else:
        print("pywebview 未安装，使用浏览器模式（pip install pywebview 可启用原生窗口）")
        if not args.no_browser:
            threading.Thread(target=lambda: (time.sleep(0.8), webbrowser.open(f"http://127.0.0.1:{args.port}")), daemon=True).start()

        if HAS_TRAY and not args.no_tray:
            _run_tray(args.port, monitor)
        else:
            try:
                app.run(host="127.0.0.1", port=args.port, debug=False, use_reloader=False)
            except KeyboardInterrupt:
                pass
            finally:
                monitor.stop()
                db.conn.close()


if __name__ == "__main__":
    main()
