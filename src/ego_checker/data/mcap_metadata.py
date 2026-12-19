"""Read recorder metadata embedded in an MCAP without writing sidecars."""
import json
from pathlib import Path

from ego_checker.data.crypto import open_source


def _metadata_payload(data):
    """Read the JSON bytes from ego.Metadata field 1."""
    from ego_checker.data.mcap import _strict_protobuf_fields

    fields = _strict_protobuf_fields(data, "ego.Metadata")
    payload = fields.get(1)
    if payload is None or payload[0] != 2:
        raise ValueError("ego.Metadata字段1缺失或类型非法")
    value = json.loads(payload[1].decode("utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError("ego.Metadata JSON必须为对象")
    return value


def read_mcap_metadata(source):
    """Return (metadata, provenance) from an MCAP JSON attachment or topic.

    Container/attachment failures are normalized to ValueError so callers can
    keep the sensor analysis result and report the metadata problem separately.
    """
    original = Path(source)
    if original.suffix.lower() != ".mcap":
        return {}, ""
    from mcap.reader import make_reader

    try:
        attachments = []
        summary = None
        with open_source(original) as stream:
            reader = make_reader(stream)
            summary = reader.get_summary()
            for attachment in reader.iter_attachments():
                if (Path(attachment.name).name.lower().startswith("meta_")
                        and Path(attachment.name).suffix.lower() == ".json"):
                    value = json.loads(attachment.data.decode("utf-8-sig"))
                    if isinstance(value, dict):
                        attachments.append((attachment.name, value))
        if len(attachments) > 1:
            raise ValueError(f"MCAP内meta_*.json附件不唯一: {original}")
        if attachments:
            name, value = attachments[0]
            return value, f"{original}#attachment:{name}"

        # 无附件时先用摘要判断 /info/metadata 是否有消息，避免为每个分片
        # 全文件扫描；摘要缺失时仍回退到消息遍历。
        if summary is not None:
            channels = getattr(summary, "channels", None) or {}
            info_channels = [channel for channel in channels.values()
                             if channel.topic == "/info/metadata"]
            statistics = getattr(summary, "statistics", None)
            counts = getattr(statistics, "channel_message_counts", None) or {}
            info_count = sum(counts.get(channel.id, 0)
                             for channel in info_channels)
            if not info_channels or info_count == 0:
                return {}, ""

        with open_source(original) as stream:
            reader = make_reader(stream)
            for schema, _channel, message in reader.iter_messages(topics=["/info/metadata"]):
                if getattr(schema, "name", "") == "ego.Metadata":
                    return _metadata_payload(message.data), f"{original}#/info/metadata"
    except MemoryError:
        raise
    except Exception as exc:  # noqa: BLE001 - normalize decoder/container errors
        raise ValueError(f"MCAP内嵌元数据读取失败: {original}: {type(exc).__name__}: {exc}") from exc
    return {}, ""
