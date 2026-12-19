# Hướng dẫn chạy demo Version 1 (Windows `cmd`)

Tài liệu này hướng dẫn từng bước chạy server, client, P2P và fallback trên Windows.

> **Bài toán hiện tại: phát hiện vật thể (10 model CV).** Cách demo chính là giao diện trình
> duyệt: chạy `python -m server.serve`, mở link `https://<IP>:8443/app/` trên điện thoại (hoặc quét
> QR ở dashboard), xem README mục *Bắt đầu nhanh*. Demo P2P giữa hai điện thoại: mở link trên máy
> A, xin model và để trang mở; máy B xin cùng model (khác cấu hình cũng được) sẽ nhận toàn bộ miếng từ A (ô **P**
> trên lưới miếng, dashboard → Truyền model). Các mục dưới đây là client Python (CLI).
Mọi lệnh chạy từ **thư mục gốc repo** (`pbl4-edge-model-distribution`). Trên Linux,
thay `\` bằng `/` và `set X=Y` bằng `export X=Y`.

## 1. Cài đặt (một lần)

Cần Python 3.10 trở lên.

```cmd
cd pbl4-edge-model-distribution
python -m venv .venv
.venv\Scripts\activate
pip install -e .[dev]
```

Tải model, sinh Registry, tải nhãn ImageNet và ảnh demo:

```cmd
python tools\download_models.py
python tools\download_assets.py
```

- `download_models.py` phải kiểm tra đủ 10 model CV. Registry 10 variant đã được commit;
  không cần chạy lại `build_registry.py`. Nếu chỉ có `generated_at` thay đổi
  trong `registry/model_registry.json` thì không cần commit file này.
- `download_assets.py` tạo `samples\imagenet_synset.txt` (1000 nhãn) và `samples\cat.jpg`,
  `samples\dog.jpg`. Nếu không tải được ảnh, tự chép một ảnh `.jpg` vào `samples\`.
- Nếu cửa sổ báo lỗi `UnicodeEncodeError` khi in tiếng Việt (thường gặp khi chuyển hướng
  output ra file), chạy `set PYTHONIOENCODING=utf-8` (hoặc `chcp 65001`) rồi chạy lại.

Kiểm tra mọi thứ hoạt động:

```cmd
python tools\protocol\validate_examples.py
python -m pytest -q
```

## 2. Chạy server

Terminal 1:

```cmd
python -m server.serve
```

(hoặc `uvicorn server.main:app --host 0.0.0.0 --port 8000`, chỉ HTTP, không in link.) Dòng log
khởi động xác nhận server sẵn sàng, ví dụ:

```
INFO    Đã nạp Registry: 10 variant, 10 ready (fasterrcnn_r50_12_int8, retinanet_resnet101, ssd_mobilenet_v1_12, ...)
INFO    Server sẵn sàng: protocol 1.0, 10 variant ready (...), selector rule-v1, giới hạn tốc độ không giới hạn, peer bật, SLO latency 500 ms, ...
```

Biến môi trường (đặt bằng `set` trước khi chạy `uvicorn`):

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `PBL4_RATE_LIMIT_KBPS` | `0` | Giới hạn tốc độ tải chung của server (kbps), 0 = không giới hạn |
| `PBL4_PEER_ENABLED` | `true` | `false` để tắt việc giao miếng cho peer |
| `PBL4_LATENCY_SLO_MS` | `500` | Ngưỡng latency; feedback vượt ngưỡng sẽ trả `switch` sang bản nhỏ hơn |
| `PBL4_PUBLIC_BASE_URL` | rỗng | URL server ghi vào plan; rỗng thì lấy theo header `Host` |
| `PBL4_REGISTRY_PATH` | `registry/model_registry.json` | Registry |
| `PBL4_MODEL_STORE` | `models` | Thư mục chứa file `.onnx` |
| `PBL4_DATA_DIR` | `data` | Nơi ghi log và feedback |
| `PBL4_PUBLIC_URL`, `PBL4_STUN_URLS`, `PBL4_TURN_*` | xem mục 7b | P2P giữa hai máy khác mạng |

Ví dụ giả lập mạng 2 Mbps để thấy thời gian tải thật:

```cmd
set PBL4_RATE_LIMIT_KBPS=2000
uvicorn server.main:app --host 0.0.0.0 --port 8000
```

Muốn bỏ giới hạn: `set PBL4_RATE_LIMIT_KBPS=` (hoặc mở terminal mới).

## 3. Chạy client theo từng mức băng thông

Terminal 2. `--bandwidth` (kbps) giả lập băng thông đo được, nên server chọn variant khác nhau;
hạn tải mặc định 60 s. `--mode none` để chỉ thấy tác động của băng thông (mặc định `--mode photo`
còn loại thêm bản chạy quá 2,5 s/ảnh trên máy này):

```cmd
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 100000
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 30000
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 20000
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 5000
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 3000
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 600
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --mode none --bandwidth 100
```

Kết quả mong đợi (ngưỡng tính từ `size_bytes` thật trong Registry, hạn 60 s; Selector chọn mAP cao nhất):

| `--bandwidth` | Variant được chọn | Vì sao |
|---|---|---|
| ≥ 52 819 kbps (ví dụ 100000) | `yolox_x` | mAP cao nhất (51,5 %), 377,8 MB tải trong 31,7 s |
| 28 900 – 52 818 (ví dụ 30000) | `yolox_l` | `yolox_x` cần 105,6 s > 60 s |
| 13 501 – 28 899 (ví dụ 20000) | `yolox_m` | `yolox_l` cần 86,7 s |
| 4 781 – 13 500 (ví dụ 5000) | `yolox_s` | `yolox_m` cần 162 s |
| 2 696 – 4 780 (ví dụ 3000) | `yolox_tiny` | `yolox_s` cần 95,6 s |
| 488 – 2 695 (ví dụ 600) | `yolox_nano` | `yolox_tiny` cần 269,6 s |
| < 488 (ví dụ 100) | lỗi 422 `NO_VARIANT_FITS`, client thoát mã 2 | không bản nào tải kịp |

Client in 7 bước: thông tin thiết bị, đăng ký (`device_class`), đo băng thông, xin model
(variant, lý do, thời gian ước tính, số miếng theo nguồn), tải từng miếng (nguồn, SHA-256),
bảng vật thể phát hiện được (độ tin cậy, hộp), phản hồi `keep`/`switch`.

Đo băng thông thật thay vì truyền `--bandwidth`: đặt `PBL4_RATE_LIMIT_KBPS` cho server rồi
bỏ `--bandwidth` khỏi lệnh client. Client tải `/api/probe` (256 KB) và tự tính kbps.

Tham số khác của client:

| Tham số | Mặc định | Ý nghĩa |
|---|---|---|
| `--deadline` | `60` | Hạn tải (giây) |
| `--preferred-variant` | không | Xin đúng một variant, bỏ qua Selector |
| `--peer-port` | `9000` | Cổng chia sẻ miếng; `0` = không chia sẻ |
| `--cache-dir` | `data\client\<device_id>` | Nơi lưu model đã tải |
| `--runs` | `20` | Số lần chạy suy luận để lấy trung vị |
| `--follow-switch` | tắt | Feedback trả `switch` thì tự xin lại bản mới (1 lần) |
| `--serve` | tắt | Giữ peer service chạy đến khi bấm Ctrl+C |

Chạy lại cùng lệnh lần hai: client gửi `have_variants`, server đã ghi nhận `complete` nên trả
plan rỗng và client dùng file trong cache. Muốn tải lại từ đầu, xóa cache:
`rmdir /s /q data\client\laptopA`.

Demo `switch`: chạy server với ngưỡng rất thấp, ví dụ `set PBL4_LATENCY_SLO_MS=1`, rồi chạy
client với `--follow-switch`; server trả `switch` sang bản nhỏ hơn và client tự xin lại.

## 4. Demo P2P bằng hai client

Hai client xin cùng model thì chia sẻ được, kể cả khác `device_class`, nên demo được trên một máy.
Mỗi client cần `--device-id` và `--peer-port` khác nhau.

Terminal 1 (server, giới hạn 2 Mbps để thấy rõ lợi ích P2P):

```cmd
set PBL4_RATE_LIMIT_KBPS=2000
uvicorn server.main:app --host 0.0.0.0 --port 8000
```

Terminal 2 (client A tải từ server rồi làm nguồn cho máy khác, giữ chạy):

```cmd
python -m client.agent --server http://localhost:8000 --device-id laptopA --image samples\dog.jpg --bandwidth 2000 --peer-port 9000 --serve
```

Đợi đến khi A in `Đang phục vụ peer ở cổng 9000`.

Terminal 3 (client B):

```cmd
python -m client.agent --server http://localhost:8000 --device-id laptopB --image samples\dog.jpg --bandwidth 2000 --peer-port 9100
```

B in `Kế hoạch tải: 7 miếng từ peer, 7 miếng từ server` cùng địa chỉ peer, các dòng
`miếng i ← peer`, và feedback có `chunks_from_peer` > 0. Terminal 2 in
`[peer] gửi miếng ... cho 127.0.0.1`. B tải nhanh hơn A vì miếng từ peer không bị giới hạn tốc độ.

## 5. Demo fallback khi peer tắt

1. Bấm Ctrl+C ở Terminal 2 để tắt peer A.
2. Terminal 3, chạy một client mới (C) không chia sẻ:

```cmd
python -m client.agent --server http://localhost:8000 --device-id laptopC --image samples\dog.jpg --bandwidth 2000 --peer-port 0
```

Server vẫn giao toàn bộ miếng cho peer (vì A, B đã báo `complete`), nhưng peer không trả lời.
C in `[cảnh báo] miếng i: peer http://...: không kết nối được (...)`, tải lại từ `fallback_url` của
server, gửi các miếng lỗi trong `bad_chunks`, và vẫn hoàn tất với SHA-256 toàn file khớp.
Sau đó server ghi `Ngừng giao peer ...` và không giao peer lỗi đó cho các lượt sau.

## 6. Nhận diện offline bằng model đã tải

Model tải về nằm lại trên đĩa ở `data\client\<device_id>\<variant_id>\` (file `.onnx` và
`variant.json`), kể cả sau khi tắt máy. `data\client\<device_id>\active.json` ghi model đang dùng.
Chỉ cần chạy `client.agent` **một lần khi có server**; các lần sau nhận diện không cần server:

```cmd
python -m client.detect
python -m client.detect --image samples\dog.jpg
python -m client.detect --image samples\dog.jpg samples\cat.jpg
python -m client.detect --image samples
```

- Bỏ `--image`: mở **hộp thoại chọn ảnh** trên máy (chọn được nhiều ảnh), nhận diện, rồi mở lại
  hộp thoại cho ảnh tiếp theo; bấm **Cancel** để thoát. Model chỉ nạp một lần cho cả phiên. Máy
  không mở được hộp thoại (Termux, SSH) thì gõ đường dẫn, hoặc kéo-thả file vào cửa sổ cmd.
  `client.agent` cũng mở hộp thoại chọn một ảnh khi bỏ `--image`.
- Nạp model một lần rồi nhận diện mọi ảnh (truyền nhiều file, hoặc thư mục ảnh .jpg .jpeg .png
  .bmp .webp), in Top-5 và latency từng ảnh. Không gọi server.
- Chỉ dùng model `complete` trong `variant.json`; kiểm kích thước và SHA-256 toàn file trước khi
  dùng; file bị sửa/hỏng thì đánh `invalid`, từ chối và báo cần tải lại.
- Chọn model: `--variant <id>` nếu có, rồi model trong `active.json`, rồi model top-1 cao nhất
  trong cache.
- Chọn cache: `--cache-dir`, rồi `--device-id`; bỏ trống thì dùng thư mục thiết bị duy nhất trong
  `data\client\` (có nhiều thì phải chọn bằng `--device-id`).

`client.agent` cũng ưu tiên model trên máy: kho đã có model `complete` đúng SHA-256 thì không
gửi `/api/request` (in `Model có sẵn trên máy`), kể cả khi server đang chạy; `--refresh` buộc hỏi
server. Không kết nối được server thì in `Chuyển sang chế độ offline`, chạy suy luận bằng model có
sẵn và bỏ qua feedback tự động (`HOÀN TẤT (offline): ...`). Cache chưa có model thì báo chưa thể
detect offline và cần chạy lại khi có kết nối server.

Sau khi đăng ký, `client.agent` theo dõi kết nối tới server (thử mở kết nối TCP mỗi 3 s, không
gửi request nên không sinh log phía server). Server đóng hoặc mạng bị ngắt thì client in
`[giờ] MẤT KẾT NỐI tới server ...`, server mở lại thì in `Đã kết nối lại server ...`. Hữu ích
nhất khi chạy `--serve` (client chạy lâu). Mất kết nối giữa lúc đang tải/gửi thì client dừng với
`[MẤT KẾT NỐI] ...`.

Demo: chạy `client.agent ... --serve` như mục 3, bấm Ctrl+C tắt server (client báo mất kết nối),
rồi chạy `client.detect`.

### Gửi đánh giá, kể cả khi server tắt

```cmd
python -m client.feedback_cli --device-id laptopB --server http://127.0.0.1:8000
```

CLI hỏi điểm 1-5, dự đoán của lần detect gần nhất có đúng không, nhãn thực tế và nhận xét (Enter
bỏ trống ở câu điểm hoặc đúng/sai là thoát, không lưu). Nếu còn đánh giá `pending` từ lần trước và
server đang chạy, CLI hỏi `Gửi N đánh giá lần trước? (y/n)`: `y` chỉ gửi các đánh giá đó, `n` giữ
chúng và nhập đánh giá mới. Đánh
giá được ghi `pending` vào `data\client\laptopB\feedback_queue.jsonl` rồi gửi ngay nếu server
chạy (server in `Feedback thủ công fb-... -> positive/negative ...`). Demo offline: tắt server,
chạy lệnh trên (client báo giữ `pending`), bật lại server rồi chạy:

```cmd
python -m client.feedback_cli --sync-pending --server http://127.0.0.1:8000
```

Bản ghi chuyển `sent` sau khi server xác nhận; chạy lại lệnh không gửi trùng.

## 7. Chạy qua hotspot hoặc Wi-Fi

1. Bật Mobile Hotspot trên laptop chạy server. IP của laptop thường là `192.168.137.1`
   (xem bằng `ipconfig`).
2. Mở firewall (cmd **Run as Administrator**):

```cmd
netsh advfirewall firewall add rule name="PBL4 server" dir=in action=allow protocol=TCP localport=8000
netsh advfirewall firewall add rule name="PBL4 peer" dir=in action=allow protocol=TCP localport=9000
```

   Thêm luật tương tự cho các cổng peer khác (ví dụ 9100) nếu dùng.
3. Trên máy client thứ hai (cùng mạng):

```cmd
python -m client.agent --server http://192.168.137.1:8000 --device-id laptopB --image samples\dog.jpg --bandwidth 2000
```

- Server lấy IP client từ chính kết nối, nên URL peer trong plan là IP thật của máy kia.
- Nếu Wi-Fi bật **AP/client isolation**, hai client không gọi được nhau: client tự fallback về
  server (xem mục 5). P2P cần mạng không chặn client-client, ví dụ hotspot của laptop.
- Nếu URL trong plan bị sai host (ví dụ đi qua NAT), đặt
  `set PBL4_PUBLIC_BASE_URL=http://192.168.137.1:8000` trước khi chạy server.

## 7b. P2P giữa hai máy khác mạng (qua Internet)

Ví dụ: server và máy A ở nhà, máy B dùng 4G/5G hoặc Wi-Fi nhà khác. Cần hai thứ mà LAN không cần:
**một link server mở được từ Internet** và (với mạng khó) **một TURN server**.

### Bước 1. Link Internet cho server

Cách đã dùng ổn định: **Tailscale Funnel** (miễn phí, link cố định, máy client không cài gì).

1. Cài Tailscale, đăng nhập **tài khoản của chính mình** (`tailscale switch --list`: dấu `*` phải ở
   tài khoản của mình; tài khoản dùng chung với người khác thì không bật Funnel trên đó).
2. Một lần: `tailscale funnel --bg 8000`, mở link nó in ra để cho phép Funnel. Lệnh in link cố định dạng
   `https://<tên-máy>.<tailnet>.ts.net`. Lần đầu có thể chờ vài phút mới mở được từ ngoài.
3. Mỗi lần demo:

```cmd
python -m server.serve --public-url https://<tên-máy>.<tailnet>.ts.net
```

Tắt link công khai sau buổi demo: `tailscale funnel reset`.

Cách khác: `python -m server.serve --tunnel` (Cloudflare Quick Tunnel, cần `cloudflared`). Không cần
tài khoản, nhưng DNS của link mới thường 4-10 phút mới có, có link không bao giờ có; server chỉ in
`LINK INTERNET ĐÃ MỞ ĐƯỢC` khi link mở được. Không nên dựa vào cách này cho buổi demo.

### Bước 2. TURN cho mạng khó (nên có)

Đo thực tế: hai Wi-Fi gia đình nối thẳng được, nhưng iPhone dùng 5G và một mạng gia đình khác thì không
(NAT đối xứng). Khi đó dữ liệu phải đi qua TURN. Đã dùng gói miễn phí của Metered (500 MB/tháng, không
cần thẻ; gói 20 GB cần thẻ):

1. Đăng ký ở https://dashboard.metered.ca/signup?tool=turnserver, chọn gói không cần thẻ.
2. **TURN Server → Add Credential → Show ICE Servers Array**: lấy username và credential.
3. Thử ở trang Trickle ICE (https://webrtc.github.io/samples/src/content/peerconnection/trickle-ice/):
   phải ra dòng loại `relay`.
4. Tạo file `.bat` **ngoài thư mục repo** (credential không được lên Git):

```bat
@echo off
chcp 65001 >nul
cd /d <đường dẫn repo>
set "PBL4_TURN_URLS=turn:global.relay.metered.ca:80,turn:global.relay.metered.ca:80?transport=tcp,turn:global.relay.metered.ca:443,turns:global.relay.metered.ca:443?transport=tcp"
set "PBL4_TURN_USERNAME=<username>"
set "PBL4_TURN_CREDENTIAL=<credential>"
python -m server.serve --public-url https://<tên-máy>.<tailnet>.ts.net
pause
```

Server in `TURN: turn:global.relay.metered.ca:80, ...` khi đọc được cấu hình, hoặc cảnh báo
`TURN: có PBL4_TURN_URLS nhưng thiếu ...` khi thiếu tài khoản (TURN bị bỏ qua, chỉ dùng STUN).
Chỉ lượt đi **qua TURN** mới tốn hạn mức (`yolox_nano` khoảng 4 MB/lượt); lượt nối thẳng không tốn.

| Biến | Ý nghĩa |
|---|---|
| `PBL4_TURN_URLS` | Địa chỉ TURN, nhiều URL cách nhau dấu phẩy |
| `PBL4_TURN_USERNAME`, `PBL4_TURN_CREDENTIAL` | Tài khoản cố định của nhà cung cấp; mọi client đều đọc được |
| `PBL4_TURN_SECRET` | `static-auth-secret` của coturn tự dựng: server cấp tài khoản tạm 1 giờ cho từng thiết bị |
| `PBL4_STUN_URLS` | Mặc định STUN của Google và Cloudflare. Đặt rỗng để chỉ P2P trong LAN |

### Bước 3. Chạy demo

1. **Máy A** (thường là chính máy server): mở `http://127.0.0.1:8000/app/`, Tuỳ chọn nâng cao → chọn
   `yolox_nano` → **Xin model**, để tab mở. Dashboard → **Thiết bị & P2P**: A phải "Đang chia sẻ".
2. **Máy B** (mạng khác): mở `https://<tên-máy>.<tailnet>.ts.net/app/` bằng cửa sổ ẩn danh, chọn
   **đúng model như A** rồi **Xin model**. Server ghép P2P theo model, không theo cấu hình máy.
3. Đọc dòng ghi chú dưới lưới miếng của B:

| B hiện | Ý nghĩa |
|---|---|
| Ô **P**, `trực tiếp qua Internet` | P2P nối thẳng xuyên NAT nhờ STUN |
| Ô **P**, `qua Internet, chuyển tiếp bằng TURN` | P2P có chuyển tiếp (dữ liệu mã hoá đầu cuối, TURN chỉ chuyển) |
| Ô **P**, `trong mạng LAN` | Hai máy cùng mạng |
| Ô **S**, `không nối được ... Máy này: ... Máy kia: ...` | Không có đường; dòng chẩn đoán cho biết NAT của từng bên. Tải từ server |

Khi đang có nhiều máy giữ cùng model, server chia miếng cho các máy đó; máy nào không nối được thì
các miếng của nó lấy từ server. Muốn kết quả rõ, chỉ để một máy gửi mở trang. Server khởi động lại thì
trang `/app` tự đăng ký lại sau vài giây.

**Client Python** cần `pip install aiortc` (hoặc `pip install -e .[p2p]`) trên cả hai máy, rồi dùng link
Internet làm `--server`:

```cmd
python -m client.agent --server https://<tên-máy>.<tailnet>.ts.net --device-id laptopA --image samples\dog.jpg --peer-port 9000 --serve
python -m client.agent --server https://<tên-máy>.<tailnet>.ts.net --device-id laptopB --image samples\dog.jpg --preferred-variant yolox_nano
```

Bước 1 in `P2P Internet: WebRTC, nhận và chia sẻ`. Hai client Python cùng LAN vẫn dùng HTTP cho nhanh;
khác mạng thì plan ghi `webrtc://laptopA`. `--no-webrtc` để tắt, `--peer-port 0` để chỉ nhận. Client
Python và trình duyệt cũng gửi miếng cho nhau được.

**An toàn.** Ai có link Internet đều xin được model và đăng ký thiết bị, nên chỉ gửi link cho người
cần. Dashboard và `/admin-api` không có đăng nhập nên bị chặn (403) với người vào từ Internet; chỉ mở
được trong LAN hoặc trên máy server. Hai máy P2P biết IP công khai của nhau. Dùng proxy hay tunnel khác
thì nó phải gửi header `X-Forwarded-For` (hoặc khai báo `--public-url`) để server nhận ra người ngoài.

## 8. Đọc log

- Log server: console và `data\logs\server-YYYYMMDD.log`. Mỗi dòng của một lượt xin model bắt
  đầu bằng `[r-0001]`: ứng viên, bị loại vì sao, Selector chọn gì, plan theo nguồn, tiến độ
  `/api/have`, miếng lỗi, hoàn tất, feedback.

```cmd
findstr "r-0003" data\logs\server-20261014.log
```

- Feedback: `data\feedback\feedback-YYYYMMDD.jsonl`, mỗi dòng một JSON gồm toàn bộ feedback
  cộng `timestamp` (UTC), `device_class`, `platform`, `runtime`, `selector_version`,
  `selector_reason`, `decision`, `data_kind`.
- Model client đã tải: `data\client\<device_id>\<variant_id>\`.

## 9. Lỗi hay gặp

| Hiện tượng | Nguyên nhân | Cách xử lý |
|---|---|---|
| `[WinError 10048]` khi chạy uvicorn | Cổng 8000 đang bị chiếm | `netstat -ano \| findstr :8000` rồi `taskkill /PID <pid> /F`, hoặc dùng `--port 8001` |
| Client in `Không mở được cổng peer ...` | Cổng peer đã có chương trình khác dùng (máy demo có dịch vụ Windows chiếm 9001) | Dùng `--peer-port` khác, ví dụ 9100 |
| `NO_VARIANT_FITS` (client thoát mã 2) | Băng thông quá thấp so với hạn | Tăng `--bandwidth` hoặc `--deadline` |
| `Thiếu file nhãn` | Chưa có `samples\imagenet_synset.txt` | `python tools\download_assets.py` |
| Server báo `4 variant, 0 ready` hoặc thiếu file | Chưa tải model / chưa sinh Registry | `python tools\download_models.py` rồi `python tools\build_registry.py` |
| Client nhận `INTERNAL: File model trên server không khớp Registry` | File `.onnx` đổi sau khi sinh Registry | Chạy lại `python tools\build_registry.py` (server tự nạp lại Registry) |
| Máy khác không kết nối được server | Firewall hoặc sai IP | Mở firewall (mục 7), kiểm tra `ipconfig`, thử `curl http://192.168.137.1:8000/api/probe?size_kb=16 -o NUL` |
| `Không mở được tunnel (chưa có cloudflared...)` | Chưa cài cloudflared | `winget install Cloudflare.cloudflared`, mở lại cmd |
| Link `trycloudflare.com` báo `ERR_NAME_NOT_RESOLVED` | Mở link trước khi Cloudflare tạo xong DNS | Chờ server in `LINK INTERNET ĐÃ MỞ ĐƯỢC`. Máy đã mở sớm thì chờ thêm vài phút, hoặc chạy `ipconfig /flushdns` (điện thoại: bật tắt chế độ máy bay) |
| Khác mạng, client ghi `không có đường trực tiếp` / `không mở được đường trực tiếp` | NAT đối xứng hoặc mạng chặn UDP | Vẫn tải được từ server; muốn P2P thì cấu hình TURN (mục 7b) |
| P2P luôn fallback | AP isolation, firewall cổng peer, hoặc peer đã tắt | Bình thường với mạng chặn P2P; mở firewall cổng peer, dùng hotspot laptop |
| Chữ tiếng Việt lỗi trong cmd | Code page cũ | `chcp 65001` |
| Tải chậm bất thường với `localhost` | Windows thử IPv6 trước | Client đã tự đổi `localhost` thành `127.0.0.1`; có thể dùng thẳng `http://127.0.0.1:8000` |
