// SPDX-License-Identifier: GPL-2.0-only
/* Shanghai Fudan Microelectronics FM19511 dual-interface NFC tag */

#include <linux/atomic.h>
#include <linux/cleanup.h>
#include <linux/counter.h>
#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/interrupt.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/ndef.h>
#include <linux/nvmem-provider.h>
#include <linux/property.h>
#include <linux/unaligned.h>

#define FM19511_CC		0x000c
#define FM19511_DATA		0x0010
#define FM19511_LOCK		0x01a8
#define FM19511_SIZE		(FM19511_LOCK - FM19511_DATA)
#define FM19511_READ_MAX	256

#define FM19511_LOW_POWER	0xffe1
#define FM19511_IRQ_MAIN	0xfff7
#define FM19511_IRQ_FIFO	0xfff8
#define FM19511_IRQ_AUX		0xfff9
#define FM19511_MASK_MAIN	0xfffa
#define FM19511_MASK_AUX	0xfffc
#define FM19511_IRQ_CFG		0xfffd
#define FM19511_WAKE		0xffff

#define FM19511_AUTO_STANDBY	0x09	/* 15 ms */
#define FM19511_MAIN_MASK	0x3e	/* RF on, RF active and auxiliary */
#define FM19511_AUX_MASK	0xbf	/* RF off */
#define FM19511_IRQ_OPEN_DRAIN	0x02	/* Active low, clear on read */

struct fm19511 {
	struct i2c_client *client;
	/* The address pointer is shared by EEPROM and interrupt reads. */
	struct mutex lock;
	struct counter_device *counter;
	struct ndef_type2 t2;
	size_t raw_start;
	size_t raw_end;
	bool suspended;
};

/* The chip expects a STOP between the address and data transactions. */
static int fm19511_read(struct fm19511 *tag, u16 addr, void *buf, size_t len)
{
	__be16 reg = cpu_to_be16(addr);
	int ret;

	ret = i2c_master_send(tag->client, (u8 *)&reg, sizeof(reg));
	if (ret != sizeof(reg))
		return ret < 0 ? ret : -EIO;

	ret = i2c_master_recv(tag->client, buf, len);
	if (ret != len)
		return ret < 0 ? ret : -EIO;

	return 0;
}

static int fm19511_wake(struct fm19511 *tag)
{
	u8 dummy;

	return fm19511_read(tag, FM19511_WAKE, &dummy, 1);
}

static int fm19511_update(struct fm19511 *tag, u16 addr, const u8 *data,
			  size_t len)
{
	u8 check[2], msg[4];
	int ret;

	ret = fm19511_read(tag, addr, check, len);
	if (ret || !memcmp(check, data, len))
		return ret;

	put_unaligned_be16(addr, msg);
	memcpy(msg + 2, data, len);
	ret = i2c_master_send(tag->client, msg, 2 + len);
	if (ret != 2 + len)
		return ret < 0 ? ret : -EIO;

	/* An ACK alone does not mean that the tag accepted the write. */
	usleep_range(5000, 5100);
	ret = fm19511_read(tag, addr, check, len);
	if (ret)
		return ret;

	return memcmp(check, data, len) ? -EIO : 0;
}

static int fm19511_read_bytes(void *priv, unsigned int addr, void *val, size_t len)
{
	struct fm19511 *tag = priv;
	u8 *p = val;
	int ret;

	lockdep_assert_held(&tag->lock);
	if (addr < FM19511_CC || addr >= FM19511_LOCK || len > FM19511_LOCK - addr)
		return -EINVAL;
	if (tag->suspended)
		return -EBUSY;

	while (len) {
		size_t n = min_t(size_t, len, FM19511_READ_MAX -
				 (addr % FM19511_READ_MAX));

		ret = fm19511_wake(tag);
		if (ret)
			return ret;
		ret = fm19511_read(tag, addr, p, n);
		if (ret)
			return ret;

		len -= n;
		addr += n;
		p += n;
	}

	return 0;
}

static int fm19511_write_bytes(void *priv, unsigned int addr, const void *val, size_t len)
{
	struct fm19511 *tag = priv;
	const u8 *p = val;
	int ret;

	lockdep_assert_held(&tag->lock);
	if (addr < FM19511_DATA || addr >= FM19511_LOCK || len > FM19511_LOCK - addr)
		return -EINVAL;
	if (tag->suspended)
		return -EBUSY;

	while (len) {
		/* The EEPROM programs at most one aligned word per cycle. */
		size_t n = min_t(size_t, len, 2 - (addr & 1));

		ret = fm19511_wake(tag);
		if (ret)
			return ret;
		ret = fm19511_update(tag, addr, p, n);
		if (ret)
			return ret;

		len -= n;
		addr += n;
		p += n;
	}

	return 0;
}

static int fm19511_nvmem_read(void *priv, unsigned int off, void *val, size_t len)
{
	struct fm19511 *tag = priv;

	guard(mutex)(&tag->lock);
	return fm19511_read_bytes(tag, FM19511_DATA + off, val, len);
}

static int fm19511_nvmem_write(void *priv, unsigned int off, void *val, size_t len)
{
	struct fm19511 *tag = priv;

	/* Keep control TLVs and lock areas out of raw maintenance writes. */
	if (off < tag->raw_start || off >= tag->raw_end || len > tag->raw_end - off)
		return -EPERM;

	guard(mutex)(&tag->lock);
	return fm19511_write_bytes(tag, FM19511_DATA + off, val, len);
}

static int fm19511_read_message(void *priv, u8 *buf, size_t *len,
				size_t *capacity, bool *readonly)
{
	struct fm19511 *tag = priv;

	guard(mutex)(&tag->lock);
	return ndef_type2_read(&tag->t2, buf, len, capacity, readonly);
}

static int fm19511_write_message(void *priv, const u8 *buf, size_t len)
{
	struct fm19511 *tag = priv;

	/* Serialize the entire replacement, including verification and rollback. */
	guard(mutex)(&tag->lock);
	return ndef_type2_write(&tag->t2, buf, len);
}

static const struct ndef_ops fm19511_ndef_ops = {
	.type = 2,
	.read = fm19511_read_message,
	.write = fm19511_write_message,
};

static const enum counter_function fm19511_functions[] = {
	COUNTER_FUNCTION_INCREASE,
};

static struct counter_count fm19511_counts[] = {
	{
		.id = 0,
		.name = "RF activity",
		.functions_list = fm19511_functions,
		.num_functions = ARRAY_SIZE(fm19511_functions),
	}, {
		.id = 1,
		.name = "RF field off",
		.functions_list = fm19511_functions,
		.num_functions = ARRAY_SIZE(fm19511_functions),
	},
};

static int fm19511_count_read(struct counter_device *counter,
			      struct counter_count *count, u64 *val)
{
	atomic64_t *counts = counter_priv(counter);

	*val = atomic64_read(&counts[count->id]);
	return 0;
}

static int fm19511_function_read(struct counter_device *counter,
				 struct counter_count *count,
				 enum counter_function *function)
{
	*function = COUNTER_FUNCTION_INCREASE;
	return 0;
}

static int fm19511_watch_validate(struct counter_device *counter,
				  const struct counter_watch *watch)
{
	if (watch->channel >= counter->num_counts ||
	    watch->event != COUNTER_EVENT_CHANGE_OF_STATE)
		return -EINVAL;

	return 0;
}

static const struct counter_ops fm19511_counter_ops = {
	.count_read = fm19511_count_read,
	.function_read = fm19511_function_read,
	.watch_validate = fm19511_watch_validate,
};

static void fm19511_event(struct fm19511 *tag, unsigned int channel)
{
	atomic64_t *counts = counter_priv(tag->counter);

	atomic64_inc(&counts[channel]);
	counter_push_event(tag->counter, COUNTER_EVENT_CHANGE_OF_STATE, channel);
}

/* Read each latch separately. A short tap may set both groups at once. */
static int fm19511_drain(struct fm19511 *tag, bool report)
{
	u8 main, fifo, aux;
	int ret, i;

	guard(mutex)(&tag->lock);
	for (i = 0; i < 3; i++) {
		ret = fm19511_wake(tag);
		if (ret)
			continue;
		ret = fm19511_read(tag, FM19511_IRQ_MAIN, &main, 1);
		if (ret)
			continue;
		if (report && (main & ~FM19511_MAIN_MASK))
			fm19511_event(tag, 0);

		ret = fm19511_read(tag, FM19511_IRQ_FIFO, &fifo, 1);
		if (ret)
			continue;
		ret = fm19511_read(tag, FM19511_IRQ_AUX, &aux, 1);
		if (ret)
			continue;
		if (report && (aux & ~FM19511_AUX_MASK))
			fm19511_event(tag, 1);
		if (!(main | fifo | aux))
			break;

		usleep_range(1000, 1100);
	}

	return ret;
}

static irqreturn_t fm19511_irq(int irq, void *data)
{
	struct fm19511 *tag = data;
	struct device *dev = &tag->client->dev;
	int ret;

	if (device_may_wakeup(dev))
		pm_wakeup_event(dev, 2000);

	/* Match the settling time before the stock driver clears the latches. */
	msleep(150);
	ret = fm19511_drain(tag, true);
	if (ret)
		dev_err_ratelimited(dev, "failed to clear RF interrupt: %d\n", ret);

	return IRQ_HANDLED;
}

static int fm19511_setup_irq(struct fm19511 *tag)
{
	struct device *dev = &tag->client->dev;
	struct counter_device *counter;
	int ret;

	ret = fm19511_drain(tag, false);
	if (ret)
		return ret;

	counter = devm_counter_alloc(dev, sizeof(atomic64_t) * ARRAY_SIZE(fm19511_counts));
	if (!counter)
		return -ENOMEM;

	tag->counter = counter;
	counter->name = "fm19511";
	counter->parent = dev;
	counter->ops = &fm19511_counter_ops;
	counter->counts = fm19511_counts;
	counter->num_counts = ARRAY_SIZE(fm19511_counts);
	ret = devm_counter_add(dev, counter);
	if (ret)
		return ret;

	ret = devm_request_threaded_irq(dev, tag->client->irq, NULL, fm19511_irq,
					IRQF_ONESHOT, dev_name(dev), tag);
	if (ret)
		return ret;

	/* Catch an edge between the initial clear and IRQ registration. */
	return fm19511_drain(tag, true);
}

static int fm19511_configure(struct fm19511 *tag)
{
	static const struct {
		u16 reg;
		u8 value;
	} settings[] = {
		{ FM19511_LOW_POWER, FM19511_AUTO_STANDBY },
		{ FM19511_MASK_MAIN, FM19511_MAIN_MASK },
		{ FM19511_MASK_AUX, FM19511_AUX_MASK },
		{ FM19511_IRQ_CFG, FM19511_IRQ_OPEN_DRAIN },
	};
	int i, ret;

	/* Only touch volatile settings, never their EEPROM shadows. */
	for (i = 0; i < ARRAY_SIZE(settings); i++) {
		ret = fm19511_wake(tag);
		if (ret)
			return ret;
		ret = fm19511_update(tag, settings[i].reg, &settings[i].value, 1);
		if (ret)
			return ret;
	}

	return 0;
}

static int fm19511_suspend(struct device *dev)
{
	struct i2c_client *client = to_i2c_client(dev);
	struct fm19511 *tag = i2c_get_clientdata(client);

	/* Finish any delayed latch reads before the adapter suspends. */
	if (client->irq)
		disable_irq(client->irq);

	guard(mutex)(&tag->lock);
	tag->suspended = true;
	return 0;
}

static int fm19511_resume(struct device *dev)
{
	struct fm19511 *tag = dev_get_drvdata(dev);
	int ret = 0;

	scoped_guard(mutex, &tag->lock) {
		if (tag->client->irq)
			ret = fm19511_configure(tag);
		tag->suspended = false;
	}
	if (!tag->client->irq)
		return 0;

	enable_irq(tag->client->irq);
	if (ret)
		return ret;

	return fm19511_drain(tag, true);
}

static DEFINE_SIMPLE_DEV_PM_OPS(fm19511_pm_ops, fm19511_suspend, fm19511_resume);

static int fm19511_probe(struct i2c_client *client)
{
	struct device *dev = &client->dev;
	struct nvmem_config config = {
		.dev = dev,
		.name = "fm19511-",
		.id = NVMEM_DEVID_AUTO,
		.owner = THIS_MODULE,
		.type = NVMEM_TYPE_EEPROM,
		.root_only = true,
		.read_only = true,
		.reg_read = fm19511_nvmem_read,
		.size = FM19511_SIZE,
		.word_size = 1,
		.stride = 1,
	};
	struct nvmem_device *nvmem;
	struct fm19511 *tag;
	u8 cc[4];
	int ret;

	if (!i2c_check_functionality(client->adapter, I2C_FUNC_I2C))
		return -EOPNOTSUPP;

	tag = devm_kzalloc(dev, sizeof(*tag), GFP_KERNEL);
	if (!tag)
		return -ENOMEM;

	tag->client = client;
	i2c_set_clientdata(client, tag);
	ret = devm_mutex_init(dev, &tag->lock);
	if (ret)
		return ret;

	ret = fm19511_wake(tag);
	if (!ret)
		ret = fm19511_read(tag, FM19511_CC, cc, sizeof(cc));
	if (ret)
		return dev_err_probe(dev, ret, "failed to read capability container\n");
	if (cc[0] != 0xe1 || cc[2] * 8 != FM19511_SIZE)
		return dev_err_probe(dev, -ENODEV, "unsupported Type 2 layout\n");

	if (client->irq) {
		ret = fm19511_configure(tag);
		if (!ret)
			ret = fm19511_setup_irq(tag);
		if (ret)
			return dev_err_probe(dev, ret, "failed to set up RF events\n");
	}

	tag->t2.priv = tag;
	tag->t2.size = FM19511_SIZE;
	tag->t2.read = fm19511_read_bytes;
	if (!device_property_read_bool(dev, "read-only")) {
		tag->t2.write = fm19511_write_bytes;
		scoped_guard(mutex, &tag->lock)
			ret = ndef_type2_data_range(&tag->t2, &tag->raw_start, &tag->raw_end);
		if (!ret)
			config.reg_write = fm19511_nvmem_write;
	}

	config.priv = tag;
	nvmem = devm_nvmem_register(dev, &config);
	if (IS_ERR(nvmem))
		return PTR_ERR(nvmem);

	return devm_ndef_register(dev, &fm19511_ndef_ops, tag, FM19511_SIZE);
}

static const struct of_device_id fm19511_of_match[] = {
	{ .compatible = "fmsh,fm19511" },
	{ }
};
MODULE_DEVICE_TABLE(of, fm19511_of_match);

static struct i2c_driver fm19511_driver = {
	.driver = {
		.name = "fm19511",
		.of_match_table = fm19511_of_match,
		.pm = pm_sleep_ptr(&fm19511_pm_ops),
	},
	.probe = fm19511_probe,
};
module_i2c_driver(fm19511_driver);

MODULE_DESCRIPTION("Fudan FM19511 NFC tag EEPROM and RF event counters");
MODULE_LICENSE("GPL");
MODULE_IMPORT_NS("COUNTER");
