/* Future Beets: uint8 pixels to a model's int8 input when that is q = x - 128 (input scale 1/255,
 * zero point -128): flips each byte's top bit. A tenth of the time of a table lookup (cv2.LUT).
 * Part of libfbdecode.so, see flip_into() in decode.py. */
#include <stddef.h>
#include <stdint.h>

void fbpre_flip(const uint8_t *restrict src, size_t src_stride, uint8_t *restrict dst, size_t dst_stride,
                size_t row_bytes, int rows)
{
    for (int r = 0; r < rows; r++, src += src_stride, dst += dst_stride)
        for (size_t i = 0; i < row_bytes; i++)
            dst[i] = src[i] ^ 0x80;
}
