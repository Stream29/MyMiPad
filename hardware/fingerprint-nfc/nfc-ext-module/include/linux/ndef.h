/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef _LINUX_NDEF_H
#define _LINUX_NDEF_H

#include <linux/types.h>

struct device;

/**
 * struct ndef_ops - access to the current message on a local NFC tag
 * @type: NFC Forum tag type number
 * @read: copy the message into a buffer of the registered size and return
 *        its length, the safe replacement capacity and write protection
 * @write: replace the complete message, rechecking the layout before writing
 *
 * Callbacks run serialized in process context. They must also serialize with
 * any other users of the same storage. Return zero or a negative errno.
 */
struct ndef_ops {
	unsigned int type;
	int (*read)(void *priv, u8 *buf, size_t *len, size_t *capacity, bool *readonly);
	int (*write)(void *priv, const u8 *buf, size_t len);
};

int devm_ndef_register(struct device *parent, const struct ndef_ops *ops,
		       void *priv, size_t size);

/**
 * struct ndef_type2 - byte access to a Type 2 Tag
 * @priv: driver context
 * @size: physical size of the data area starting at byte 16
 * @read: read bytes at an absolute tag offset, including the CC at byte 12
 * @write: update data bytes, or NULL for a read-only device
 *
 * Hold the storage lock across the entire operation. Callbacks return zero
 * or a negative errno.
 */
struct ndef_type2 {
	void *priv;
	size_t size;
	int (*read)(void *priv, unsigned int off, void *buf, size_t len);
	int (*write)(void *priv, unsigned int off, const void *buf, size_t len);
};

int ndef_type2_data_range(const struct ndef_type2 *tag, size_t *start, size_t *end);
int ndef_type2_read(const struct ndef_type2 *tag, u8 *buf, size_t *len,
		    size_t *capacity, bool *readonly);
int ndef_type2_write(const struct ndef_type2 *tag, const u8 *buf, size_t len);
#endif
