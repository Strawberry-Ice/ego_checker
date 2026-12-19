"""Synthetic ego.GloveImu protobuf fixture for parser tests."""
from tests.fixtures.raw_image_fixture import varint


def integer(field, value):
    return varint(field << 3) + varint(value)


def glove_message(timestamp, *, board_id=1, node_id=1, sensor_type=None,
                  valid=None, usb_seq=4, sync_count=1, status=None):
    fields = [integer(1, timestamp), integer(2, timestamp), integer(3, 1),
              integer(4, usb_seq), integer(5, board_id), integer(6, node_id),
              integer(7, sync_count), integer(8, 1)]
    if sensor_type is not None:
        fields.append(integer(24, sensor_type))
    if valid is not None:
        fields.append(integer(30, valid))
    if status is not None:
        fields.append(integer(22, status))
    fields.append(integer(23, 1))
    return b"".join(fields)
