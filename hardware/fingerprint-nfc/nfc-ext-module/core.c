// SPDX-License-Identifier: GPL-2.0-only
/* Complete NFC Data Exchange Format messages on locally attached tags. */
#include <linux/cdev.h>
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/idr.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/uio.h>
#include <linux/unaligned.h>

#include "internal.h"

#define NDEF_MB		BIT(7)
#define NDEF_ME		BIT(6)
#define NDEF_CF		BIT(5)
#define NDEF_SR		BIT(4)
#define NDEF_IL		BIT(3)
#define NDEF_TNF	GENMASK(2, 0)
#define TNF_EMPTY	0
#define TNF_UNKNOWN	5
#define TNF_UNCHANGED	6
#define TNF_RESERVED	7

/* Distinguish incomplete input from malformed records without parsing payloads. */
int ndef_validate(const u8 *data, size_t len, size_t capacity)
{
	bool chunk = false;
	size_t pos = 0;

	if (len > capacity)
		return -ENOSPC;

	while (pos < len) {
		u8 flags = data[pos], tnf = flags & NDEF_TNF;
		size_t header = (flags & NDEF_SR) ? 3 : 6;
		bool continuation = tnf == TNF_UNCHANGED;
		u8 type, id;
		u32 payload;
		u64 size;

		if (!!(flags & NDEF_MB) != !pos || tnf == TNF_RESERVED ||
		    chunk != continuation ||
		    (chunk && (flags & NDEF_IL)) ||
		    ((flags & NDEF_CF) && (flags & NDEF_ME)))
			return -EBADMSG;

		if (flags & NDEF_IL)
			header++;
		if (len - pos < header)
			return -EAGAIN;

		type = data[pos + 1];
		payload = (flags & NDEF_SR) ? data[pos + 2] :
			  get_unaligned_be32(data + pos + 2);
		id = (flags & NDEF_IL) ? data[pos + header - 1] : 0;
		if ((tnf == TNF_EMPTY && (type || payload || id || (flags & NDEF_CF))) ||
		    (tnf >= TNF_UNKNOWN && type) ||
		    (tnf > TNF_EMPTY && tnf < TNF_UNKNOWN && !type))
			return -EBADMSG;

		size = (u64)payload + header + type + id;
		if (size > capacity - pos)
			return -ENOSPC;
		if (size > len - pos)
			return -EAGAIN;

		pos += size;
		chunk = flags & NDEF_CF;
		if (flags & NDEF_ME)
			return pos == len ? 0 : -EBADMSG;
	}
	return -EAGAIN;
}

struct ndef_device {
	struct device dev;
	struct cdev cdev;
	/* Serializes the callbacks and disconnect against live descriptors. */
	struct mutex lock;
	const struct ndef_ops *ops;
	void *priv;
	size_t size;
	bool writer;
};

struct ndef_file {
	struct ndef_device *tag;
	/* Protect snapshot and input state shared by duplicated descriptors. */
	struct mutex lock;
	u8 *snapshot;
	size_t len;
	size_t offset;
	u8 *input;
	size_t used;
	size_t capacity;
	bool committed;
};

static dev_t ndef_devt;
static DEFINE_IDA(ndef_ids);
static const struct class ndef_class = {
	.name = "ndef",
};

static struct ndef_device *to_ndef(struct device *dev)
{
	return container_of(dev, struct ndef_device, dev);
}

static int ndef_fetch(struct ndef_device *tag, u8 *buf, size_t *len,
		      size_t *capacity, bool *readonly)
{
	int ret;

	lockdep_assert_held(&tag->lock);
	if (!tag->ops)
		return -ENODEV;
	ret = tag->ops->read(tag->priv, buf, len, capacity, readonly);
	if (ret)
		return ret;
	if (*len > tag->size || *capacity > tag->size)
		return -EIO;
	if (!tag->ops->write)
		*readonly = true;
	return 0;
}

static ssize_t type_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct ndef_device *tag = to_ndef(dev);

	guard(mutex)(&tag->lock);
	if (!tag->ops)
		return -ENODEV;
	return sysfs_emit(buf, "%u\n", tag->ops->type);
}
static DEVICE_ATTR_RO(type);

static ssize_t ndef_info(struct device *dev, char *buf, bool show_capacity)
{
	struct ndef_device *tag = to_ndef(dev);
	size_t len, capacity;
	bool readonly;
	int ret;

	u8 *msg __free(kfree_sensitive) = kmalloc(tag->size, GFP_KERNEL);

	if (!msg)
		return -ENOMEM;

	guard(mutex)(&tag->lock);
	ret = ndef_fetch(tag, msg, &len, &capacity, &readonly);
	if (ret)
		return ret;

	return sysfs_emit(buf, "%zu\n", show_capacity ? capacity : (size_t)readonly);
}

static ssize_t capacity_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return ndef_info(dev, buf, true);
}
static DEVICE_ATTR_RO(capacity);

static ssize_t readonly_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return ndef_info(dev, buf, false);
}
static DEVICE_ATTR_RO(readonly);

static struct attribute *ndef_attrs[] = {
	&dev_attr_type.attr,
	&dev_attr_capacity.attr,
	&dev_attr_readonly.attr,
	NULL
};
ATTRIBUTE_GROUPS(ndef);

static int ndef_open(struct inode *inode, struct file *file)
{
	struct ndef_device *tag = container_of(inode->i_cdev, struct ndef_device, cdev);
	struct ndef_file *ctx __free(kfree) = kzalloc_obj(*ctx);
	size_t len;
	bool readonly;
	int ret;

	if (!ctx)
		return -ENOMEM;

	guard(mutex)(&tag->lock);
	if (!tag->ops)
		return -ENODEV;
	if (file->f_mode & FMODE_WRITE) {
		u8 *buf __free(kfree_sensitive) = kmalloc(tag->size, GFP_KERNEL);

		if (tag->writer)
			return -EBUSY;
		if (!buf)
			return -ENOMEM;
		ret = ndef_fetch(tag, buf, &len, &ctx->capacity, &readonly);
		if (ret)
			return ret;
		if (readonly)
			return -EROFS;
		ctx->input = no_free_ptr(buf);
		tag->writer = true;
	}
	get_device(&tag->dev);
	ctx->tag = tag;
	mutex_init(&ctx->lock);
	file->private_data = no_free_ptr(ctx);
	return stream_open(inode, file);
}

static ssize_t ndef_read(struct kiocb *iocb, struct iov_iter *to)
{
	struct ndef_file *ctx = iocb->ki_filp->private_data;
	struct ndef_device *tag = ctx->tag;
	size_t n;

	if (!iov_iter_count(to))
		return 0;

	guard(mutex)(&ctx->lock);
	if (!ctx->snapshot) {
		u8 *buf __free(kfree_sensitive) = kmalloc(tag->size, GFP_KERNEL);
		size_t capacity;
		bool readonly;
		int ret;

		if (!buf)
			return -ENOMEM;
		scoped_guard(mutex, &tag->lock)
			ret = ndef_fetch(tag, buf, &ctx->len, &capacity, &readonly);
		if (ret)
			return ret;
		if (ctx->len && ndef_validate(buf, ctx->len, tag->size))
			return -EBADMSG;
		ctx->snapshot = no_free_ptr(buf);
	}

	if (ctx->offset == ctx->len)
		return 0;
	n = copy_to_iter(ctx->snapshot + ctx->offset, ctx->len - ctx->offset, to);
	ctx->offset += n;
	return n ? n : -EFAULT;
}

static ssize_t ndef_write(struct kiocb *iocb, struct iov_iter *from)
{
	struct ndef_file *ctx = iocb->ki_filp->private_data;
	struct ndef_device *tag = ctx->tag;
	size_t n = iov_iter_count(from);
	int ret;

	if (!n)
		return 0;

	guard(mutex)(&ctx->lock);
	if (ctx->committed)
		return -EALREADY;
	if (n > ctx->capacity - ctx->used)
		return -ENOSPC;
	if (!copy_from_iter_full(ctx->input + ctx->used, n, from))
		return -EFAULT;

	ret = ndef_validate(ctx->input, ctx->used + n, ctx->capacity);
	if (ret == -EAGAIN) {
		if (ctx->used + n == ctx->capacity)
			return -ENOSPC;
		ctx->used += n;
		return n;
	}
	if (ret)
		return ret;

	/* The write containing the last record reports the hardware result. */
	guard(mutex)(&tag->lock);
	if (!tag->ops)
		return -ENODEV;
	ret = tag->ops->write(tag->priv, ctx->input, ctx->used + n);
	if (ret)
		return ret;

	ctx->committed = true;
	return n;
}

static int ndef_fsync(struct file *file, loff_t start, loff_t end, int datasync)
{
	struct ndef_file *ctx = file->private_data;

	guard(mutex)(&ctx->lock);
	return ctx->used && !ctx->committed ? -EBADMSG : 0;
}

static int ndef_release(struct inode *inode, struct file *file)
{
	struct ndef_file *ctx = file->private_data;
	struct ndef_device *tag = ctx->tag;

	if (ctx->input) {
		guard(mutex)(&tag->lock);
		tag->writer = false;
	}
	kfree_sensitive(ctx->snapshot);
	kfree_sensitive(ctx->input);
	kfree(ctx);
	put_device(&tag->dev);
	return 0;
}

static const struct file_operations ndef_fops = {
	.owner = THIS_MODULE,
	.open = ndef_open,
	.read_iter = ndef_read,
	.write_iter = ndef_write,
	.fsync = ndef_fsync,
	.release = ndef_release,
};

static void ndef_free(struct device *dev)
{
	ida_free(&ndef_ids, MINOR(dev->devt));
	kfree(to_ndef(dev));
}

static void ndef_remove(void *data)
{
	struct ndef_device *tag = data;

	scoped_guard(mutex, &tag->lock)
		tag->ops = NULL;
	cdev_device_del(&tag->cdev, &tag->dev);
	put_device(&tag->dev);
}

int devm_ndef_register(struct device *parent, const struct ndef_ops *ops,
		       void *priv, size_t size)
{
	struct ndef_device *tag;
	int id, ret;

	if (!ops || !ops->read || !size)
		return -EINVAL;

	id = ida_alloc_max(&ndef_ids, MINORMASK, GFP_KERNEL);
	if (id < 0)
		return id;
	tag = kzalloc_obj(*tag);
	if (!tag) {
		ida_free(&ndef_ids, id);
		return -ENOMEM;
	}
	mutex_init(&tag->lock);
	tag->ops = ops;
	tag->size = size;
	tag->priv = priv;
	device_initialize(&tag->dev);
	tag->dev.devt = MKDEV(MAJOR(ndef_devt), id);
	tag->dev.class = &ndef_class;
	tag->dev.groups = ndef_groups;
	tag->dev.parent = parent;
	tag->dev.release = ndef_free;
	ret = dev_set_name(&tag->dev, "ndef%d", id);
	if (ret)
		goto err_put;

	cdev_init(&tag->cdev, &ndef_fops);
	tag->cdev.owner = THIS_MODULE;
	ret = cdev_device_add(&tag->cdev, &tag->dev);
	if (ret) {
		/* An open may have raced with a failed device_add(). */
		scoped_guard(mutex, &tag->lock)
			tag->ops = NULL;
		goto err_put;
	}
	return devm_add_action_or_reset(parent, ndef_remove, tag);

err_put:
	put_device(&tag->dev);
	return ret;
}
EXPORT_SYMBOL_GPL(devm_ndef_register);

static int __init ndef_init(void)
{
	int ret;

	ret = alloc_chrdev_region(&ndef_devt, 0, MINORMASK + 1, "ndef");
	if (ret)
		return ret;
	ret = class_register(&ndef_class);
	if (ret)
		unregister_chrdev_region(ndef_devt, MINORMASK + 1);
	return ret;
}
subsys_initcall(ndef_init);

static void __exit ndef_exit(void)
{
	class_unregister(&ndef_class);
	unregister_chrdev_region(ndef_devt, MINORMASK + 1);
	ida_destroy(&ndef_ids);
}
module_exit(ndef_exit);

MODULE_DESCRIPTION("NFC Data Exchange Format message devices");
MODULE_LICENSE("GPL");
