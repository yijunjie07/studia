import requests

from core.log import Logger

logger = Logger(__name__).get_log()


def create_session():
    """
    创建一个带默认 User-Agent 的 requests.Session
    """
    session = requests.Session()
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36"
    })
    return session


def parse_response(response, endpoint=""):
    """
    解析 API 响应：
    - 如果有 "code" 且为 200，返回 "data" 或完整 data
    - 如果没有 "code"，直接返回解析后的 JSON 数据
    - 解析失败时返回 None
    """
    where = f"（{endpoint}）" if endpoint else ""
    try:
        data = response.json()

        # 如果是列表，直接返回
        if isinstance(data, list):
            return data

        # 如果包含 "code" 且为 200，返回 "data" 或完整 data
        if isinstance(data, dict):
            if "code" in data:
                if data["code"] == 200:
                    return data.get("data", data)  # 优先返回 data["data"]
                else:
                    logger.error(f"API 请求失败{where} code={data.get('code')}: {data.get('msg', '未知错误')}")
                    return None
            else:
                # 没有 "code" 字段，直接返回整个 data
                return data

        # 其他情况（如字符串、整数等），记录错误日志
        logger.error(f"API 返回未知格式{where}: {data}")
        return None

    except ValueError:
        logger.error(f"解析 JSON 失败{where}")
        return None


def course_page(payload):
    """Keep the server's total even when the course rows are wrapped in data."""
    if not isinstance(payload, dict):
        return payload
    if str(payload.get("code", 200)) != "200":
        return None
    data = payload.get("data")
    if not isinstance(payload.get("rows"), list):
        if isinstance(data, list):
            payload = dict(payload, rows=data)
        elif isinstance(data, dict):
            payload = {**payload, **data}
    if payload.get("rows") is None and str(payload.get("total")) == "0":
        return dict(payload, rows=[])
    return payload


def parse_duration(duration: str) -> int:
    """
    将 'HH:MM:SS.sss' 或 'HH:MM:SS' 格式的 duration 转换为整数秒数。

    :param duration: 时间字符串，例如 '00:00:20.1670000' 或 '00:00:31'
    :return: 对应的总秒数（int）
    """
    if ':' in str(duration):
        h, m, s = duration.split(":")  # 拆分时、分、秒
        s = float(s)  # 处理可能的毫秒部分
        return int(float(h) * 3600 + float(m) * 60 + s)  # 转换为整数秒
    else:
        return int(duration)


def get_mp3_duration(mp3_url: str) -> float:
    """
    获取在线 MP3 文件的时长（支持 CBR 和 VBR）

    只接受 MPEG Layer III 帧头：AAC（ADTS 0xFFF1）、MPEG Layer I/II 的帧头字节与 MP3 相似，
    误当成 Layer III 会算错比特率（AAC 时长约为实际 3 倍）。

    :param mp3_url: MP3 文件的 URL
    :return: MP3 时长（秒），找不到 Layer III 帧时返回 0.0
    """
    response = requests.get(mp3_url, stream=True, timeout=(10, 30))
    try:
        if response.status_code != 200:
            raise Exception("无法下载 MP3 文件")
        # 读取前 100KB 数据；关闭流，包括读取超时的情况。
        data = response.raw.read(100000)
    finally:
        response.close()

    # MPEG 版本映射表
    mpeg_versions = {
        0b00: "MPEG-2.5",
        0b01: None,  # 保留，不使用
        0b10: "MPEG-2",
        0b11: "MPEG-1"
    }

    # 采样率表（按 MPEG 版本索引）
    sample_rates = {
        "MPEG-1": [44100, 48000, 32000, None],
        "MPEG-2": [22050, 24000, 16000, None],
        "MPEG-2.5": [11025, 12000, 8000, None]
    }

    # MP3 比特率表（Layer III）
    _mpeg2_bitrates = [None, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]
    bitrates = {
        "MPEG-1": [None, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
        "MPEG-2": _mpeg2_bitrates,
        "MPEG-2.5": _mpeg2_bitrates,
    }

    file_size = int(response.headers.get("Content-Length", 0))
    if file_size == 0:
        raise Exception("无法获取文件大小")

    frame_count = 0
    total_bitrate = 0

    i = 0
    while i < len(data) - 4:
        # 查找 MP3 帧同步字节（0xFF Ex）
        if data[i] == 0xFF and (data[i + 1] & 0xE0) == 0xE0:
            # Layer bits (3/2/1) must be 0b01: Layer III. AAC ADTS and Layer I/II use other values.
            if ((data[i + 1] >> 1) & 0x03) != 0b01:
                i += 1
                continue

            # 解析 MPEG 版本
            mpeg_version_id = (data[i + 1] >> 3) & 0x03
            mpeg_version = mpeg_versions.get(mpeg_version_id)
            if not mpeg_version:
                i += 1
                continue

            # 解析比特率索引
            version_bitrates = bitrates.get(mpeg_version)
            bitrate_index = (data[i + 2] >> 4) & 0x0F
            if not version_bitrates or bitrate_index == 0 or bitrate_index >= len(version_bitrates):
                i += 1
                continue

            bitrate_kbps = version_bitrates[bitrate_index]
            if not bitrate_kbps:
                i += 1
                continue
            bitrate = bitrate_kbps * 1000  # 转换为 bps

            # 解析采样率索引
            version_sample_rates = sample_rates.get(mpeg_version)
            sample_rate_index = (data[i + 2] >> 2) & 0x03
            if not version_sample_rates or sample_rate_index >= len(version_sample_rates):
                i += 1
                continue

            sample_rate = version_sample_rates[sample_rate_index]
            if not sample_rate:
                i += 1
                continue

            # 计算帧大小
            padding = (data[i + 2] >> 1) & 0x01
            slot_factor = 144 if mpeg_version == "MPEG-1" else 72
            frame_size = int((slot_factor * bitrate) / sample_rate + padding)

            # 统计比特率和帧数
            total_bitrate += bitrate
            frame_count += 1

            # 跳到下一个帧
            i += frame_size
        else:
            i += 1

    if frame_count == 0:
        return 0.0

    # 计算平均比特率
    avg_bitrate = total_bitrate / frame_count

    # 计算时长
    duration = (file_size * 8) / avg_bitrate
    return duration
