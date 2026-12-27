"""Đo token bucket và P2P bằng trang /app thật trong Chrome (mục 8.4.5 của báo cáo).

Đặt file này ở thư mục gốc repo rồi chạy:
    python do_thuc_nghiem.py thu     chạy thử nhanh (khoảng 1 phút)
    python do_thuc_nghiem.py         đo thật (khoảng 20 phút)
Cần: pip install playwright  (dùng Chrome có sẵn: đặt biến CHROME nếu Chrome nằm chỗ khác)
Kết quả nằm trong thư mục ket_qua_do (thu: ket_qua_thu) và file .zip cùng tên. Máy chủ dùng CSDL riêng trong
thư mục tạm nên không đụng tới data/ của nhóm.
Máy chủ và các trình duyệt chạy trên cùng một máy; giới hạn tốc độ do token bucket của máy chủ tạo ra.
Mỗi lượt dùng một hồ sơ trình duyệt mới nên không có model lưu sẵn.
"""
import asyncio, json, os, platform, re, shutil, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
from playwright.async_api import async_playwright

PORT = 8011
URL = f"http://localhost:{PORT}"
THU = len(sys.argv) > 1 and sys.argv[1] == "thu"
ROOT = Path(__file__).resolve().parent
if not (ROOT / "server" / "serve.py").exists():
    sys.exit("Hãy đặt do_thuc_nghiem.py vào thư mục pbl4-edge-model-distribution (nơi có thư mục server).")
os.chdir(ROOT)
OUT = ROOT / ("ket_qua_thu" if THU else "ket_qua_do")
OUT.mkdir(exist_ok=True)
DATA = tempfile.mkdtemp(prefix="pbl4_do_")
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass
CHROME = next((c for c in (
    os.environ.get("CHROME"), shutil.which("google-chrome"), shutil.which("chrome"),
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
) if c and Path(c).exists()), None)
if CHROME is None:
    sys.exit("Không tìm thấy Chrome. Đặt biến CHROME bằng đường dẫn tới chrome.exe.")
KQ = []


def server(rate):
    env = dict(os.environ, PBL4_RATE_LIMIT_KBPS=str(rate), PBL4_STUN_URLS="", PBL4_TURN_URLS="", PBL4_DATA_DIR=DATA, PYTHONIOENCODING="utf-8")
    p = subprocess.Popen([sys.executable, "-m", "server.serve", "--no-https", "--port", str(PORT)], env=env,
                         stdout=open(OUT / f"server_{rate}.log", "a", encoding="utf-8"), stderr=subprocess.STDOUT)
    for _ in range(240):
        if p.poll() is not None:
            raise RuntimeError(f"Máy chủ không khởi động được, xem {OUT / f'server_{rate}.log'}")
        try:
            urllib.request.urlopen(URL + "/admin-api/summary", timeout=2); return p
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("server không chạy")


async def may(browser, ten):
    ctx = await browser.new_context(viewport={"width": 430, "height": 940}, device_scale_factor=2)
    pg = await ctx.new_page()
    await pg.goto(URL + "/app/")
    await pg.fill("#login-name", ten); await pg.click("#login-form button[type=submit]")
    await pg.wait_for_function("document.querySelector('#device-id').textContent.length>3")
    await pg.wait_for_timeout(1500)
    return ctx, pg


async def xin(pg, model=None, mode="photo"):
    await pg.check(f"input[name=mode][value={mode}]", force=True)
    if model:
        await pg.evaluate("document.querySelector('details.disclosure').open=true")
        await pg.select_option("#preferred", model)
    await pg.click("#request-btn")
    for _ in range(1200):
        t = await pg.inner_text("#progress")
        m = re.search(r"kiểm SHA-256\s*·\s*([\d.,]+)\s*(ms|s)\s*·\s*(\d+) miếng từ server(?:, (\d+) từ máy khác)?", t)
        if m and "Bạn đã nhận được mô hình" in t:
            v = float(m[1].replace(".", "").replace(",", ".")) / (1000 if m[2] == "ms" else 1)
            return v, int(m[3]), int(m[4] or 0), t
        if "NO_VARIANT" in t or "Không có phiên bản" in t: return None, 0, 0, t
        await pg.wait_for_timeout(100)
    raise RuntimeError(t)


def lan_cuoi(ten):
    r = json.load(urllib.request.urlopen(URL + "/admin-api/requests"))
    items = r.get("items") or r.get("requests") or r
    return max((x for x in items if ten in json.dumps(x, ensure_ascii=False)), key=lambda x: x["request_id"])


async def ghi(phep, rate, lan, pg, kq):
    dev = (await pg.inner_text("#device-id")).strip(); r = lan_cuoi(dev)
    d = json.load(urllib.request.urlopen(f"{URL}/admin-api/requests/{r['request_id']}"))
    KQ.append(dict(phep=phep, gioi_han_kbps=rate, lan=lan, request=r["request_id"], tai_s=kq[0], tu_server=kq[1], tu_may_khac=kq[2], chi_tiet=d))
    print(phep, rate, "lần", lan, r["request_id"], "tải %.1f s" % kq[0] if kq[0] else "không", "server", kq[1], "peer", kq[2], flush=True)
    return r["request_id"]


async def main():
    async with async_playwright() as p:
        b = await p.chromium.launch(executable_path=CHROME, args=["--no-sandbox"] if platform.system() == "Linux" else [])
        may_do = dict(ngay=time.strftime("%d/%m/%Y %H:%M"), he_dieu_hanh=platform.platform(), cpu=platform.processor(),
                      so_luong_cpu=os.cpu_count(), python=platform.python_version(), chrome=b.version)
        json.dump(may_do, open(OUT / "may_do.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        for rate, n in (((200000, 1),) if THU else ((3000, 3), (5000, 3), (10000, 3))):
            s = server(rate)
            try:
                for i in range(1, n + 1):  # 1. token bucket: một máy, để máy chủ tự chọn, chế độ Ảnh chụp
                    c, g = await may(b, f"May B{i}")
                    rid = await ghi("token bucket", rate, i, g, await xin(g))
                    if i == 1:
                        await g.screenshot(path=OUT / f"app_token_bucket_{rate}.png", full_page=True)
                        u = await (await b.new_context(viewport={"width": 1366, "height": 900}, device_scale_factor=2)).new_page()
                        await u.goto(URL + "/ui/#/transfers/" + rid); await u.wait_for_timeout(2500)
                        await u.screenshot(path=OUT / f"ui_token_bucket_{rate}.png"); print(u.url)
                    await c.close(); await asyncio.sleep(2)
                if rate == 3000 or THU:
                    # 2. P2P so với chỉ tải từ máy chủ: cùng yolox_tiny
                    for i in range(1, 4):
                        c, g = await may(b, f"May S{i}")
                        await ghi("yolox_tiny từ máy chủ", rate, i, g, await xin(g, "yolox_tiny")); await c.close(); await asyncio.sleep(2)
                    ca, ga = await may(b, "May A"); await xin(ga, "yolox_tiny"); await asyncio.sleep(4)
                    for i in range(1, 4):
                        c, g = await may(b, f"May P{i}")
                        rid = await ghi("yolox_tiny qua P2P", rate, i, g, await xin(g, "yolox_tiny"))
                        if i == 1:
                            await g.screenshot(path=OUT / "app_p2p.png", full_page=True)
                            await u.goto("about:blank"); await u.goto(URL + "/ui/#/transfers/" + rid); await u.wait_for_timeout(2500)
                            await u.screenshot(path=OUT / "ui_p2p.png")
                        await c.close(); await asyncio.sleep(3)
                    await ca.close(); await asyncio.sleep(2)
                    # 3. hai máy tải cùng lúc từ máy chủ, dùng chung một thùng thẻ
                    for i in range(1, 4):
                        (c1, g1), (c2, g2) = await may(b, f"May X{i}"), await may(b, f"May Y{i}")
                        k1, k2 = await asyncio.gather(xin(g1, "yolox_nano"), xin(g2, "yolox_nano"))
                        await ghi("hai máy cùng lúc (X)", rate, i, g1, k1); await ghi("hai máy cùng lúc (Y)", rate, i, g2, k2)
                        await c1.close(); await c2.close(); await asyncio.sleep(2)
            finally:
                s.terminate(); s.wait()
                json.dump(KQ, open(OUT / "ket_qua.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        await b.close()

def tom_tat():
    print("\n%-24s %9s %-11s %10s %9s %8s %8s" % ("Phép đo", "kbps", "Phiên bản", "Ước tính", "Thực tế", "Máy chủ", "Máy khác"))
    for k in KQ:
        d = k["chi_tiet"]
        print("%-24s %9d %-11s %8.1f s %7.1f s %8d %8d" % (k["phep"], k["gioi_han_kbps"], d["variant_id"],
              d["estimated_download_s"], k["tai_s"], k["tu_server"], k["tu_may_khac"]))
    print("\nXong. Kết quả:", shutil.make_archive(str(OUT), "zip", OUT))


print("Đang", "chạy thử" if THU else "đo thật (khoảng 20 phút, đừng để máy ngủ)", flush=True)
try:
    asyncio.run(main())
    tom_tat()
finally:
    shutil.rmtree(DATA, ignore_errors=True)
