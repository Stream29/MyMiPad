/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef _NDEF_INTERNAL_H
#define _NDEF_INTERNAL_H
#include <linux/ndef.h>
int ndef_validate(const u8 *data, size_t len, size_t capacity);
#endif
