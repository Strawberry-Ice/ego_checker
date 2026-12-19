"""D3B RawImage wire contract with synthetic pixels and explicit timestamps.

The descriptor below is copied verbatim from the schema in
EGO-D3B_AZT9A61000C_20261104_155840/part0001/
EGO-D3B_AZT9A61000C_20261104_155840_depth_part0001.mcap.
Schema SHA256: 40de5f0307893b49993388c45468247896cc55baee5baea09e91e577fe217699.
Generated messages are test fixtures, not original acquisition records.
"""

RAW_IMAGE_SCHEMA = bytes.fromhex(
    '0a670a1f676f6f676c652f70726f746f6275662f74696d657374616d702e70726f746f'
    '120f676f6f676c652e70726f746f627566222b0a0954696d657374616d70120f0a07'
    '7365636f6e6473180120012803120d0a056e616e6f73180220012805620670726f746f33'
    '0ae7010a17666f78676c6f76652f526177496d6167652e70726f746f1208666f78676c'
    '6f76651a1f676f6f676c652f70726f746f6275662f74696d657374616d702e70726f746f'
    '2298010a08526177496d616765122d0a0974696d657374616d7018012001280b321a2e'
    '676f6f676c652e70726f746f6275662e54696d657374616d70120d0a057769647468'
    '18022001280d120e0a0668656967687418032001280d12100a08656e636f64696e67'
    '180420012809120c0a047374657018052001280d120c0a046461746118062001280c'
    '12100a086672616d655f6964180720012809620670726f746f33'
)


def varint(value):
    result = bytearray()
    while value > 127:
        result.append((value & 127) | 128)
        value >>= 7
    result.append(value)
    return bytes(result)


def number(field, value):
    return varint(field << 3) + varint(value)


def blob(field, value):
    return varint(field << 3 | 2) + varint(len(value)) + value


def raw_image_fields(timestamp_us, *, width=2, height=1, step=4,
                     encoding=b'16UC1', pixels=None, frame_id=b'camera_depth'):
    seconds, micros = divmod(timestamp_us, 1_000_000)
    return {
        1: blob(1, number(1, seconds) + number(2, micros * 1000)),
        2: number(2, width), 3: number(3, height), 4: blob(4, encoding),
        5: number(5, step), 6: blob(6, bytes(height * step) if pixels is None else pixels),
        7: blob(7, frame_id),
    }


def raw_image_message(timestamp_us, **kwargs):
    return b''.join(raw_image_fields(timestamp_us, **kwargs).values())
