/* Exercise the D1s /dev node with the USB gadget in management mode.
 * Takes over BLE temporarily. No pairing, scanning or persistent writes.
 */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define DEVICE "/dev/epass-bmc-hci"
#define COMPAT _IO('H', 1)
#define CHECK(expr) do { if (!(expr)) { \
	fprintf(stderr, "line %d: %s (errno %d)\n", __LINE__, #expr, errno); \
	exit(EXIT_FAILURE); \
} } while (0)

static long long now_ms(void)
{
	struct timespec ts;
	CHECK(clock_gettime(CLOCK_MONOTONIC, &ts) == 0);
	return ts.tv_sec * 1000LL + ts.tv_nsec / 1000000;
}

static ssize_t receive(int fd, uint8_t *buf, size_t size)
{
	long long until = now_ms() + 2000;
	ssize_t n;

	do {
		n = read(fd, buf, size);
		if (n >= 0 || errno != EAGAIN)
			return n;
		usleep(1000);
	} while (now_ms() < until);
	errno = ETIMEDOUT;
	return -1;
}

static void command(int fd, uint16_t opcode, uint8_t *event, size_t expected)
{
	const uint8_t cmd[] = { 1, opcode & 0xff, opcode >> 8, 0 };
	long long until = now_ms() + 2000;
	ssize_t n;

	do {
		n = write(fd, cmd, sizeof(cmd));
		if (n >= 0 || errno != EAGAIN)
			break;
		usleep(1000);
	} while (now_ms() < until);
	CHECK(n == sizeof(cmd));
	/* A short read must leave exactly the same packet available. */
	CHECK(receive(fd, event, 2) == -1 && errno == EMSGSIZE);
	n = receive(fd, event, 1029);
	CHECK(n == (ssize_t)expected && event[0] == 4 && event[1] == 0x0e);
	CHECK(event[2] == n - 3 && event[3] && event[4] == cmd[1] &&
	      event[5] == cmd[2] && event[6] == 0);
}

static void session(int compat, int expire)
{
	uint8_t event[1029];
	const uint8_t bad[][5] = {
		{ 1, 3, 12, 2, 0 }, { 2, 0, 0, 1, 0 }, { 4, 0x0e, 2, 0, 0 }
	};
	long long start = now_ms();
	int fd = open(DEVICE, O_RDWR | O_CLOEXEC);

	CHECK(fd >= 0);
	printf("open=%lldms compat=%d\n", now_ms() - start, compat);
	CHECK(open(DEVICE, O_RDWR) == -1 && errno == EBUSY);
	if (compat)
		CHECK(ioctl(fd, COMPAT, 0) == 0);
	for (size_t i = 0; i < sizeof(bad) / sizeof(*bad); i++)
		CHECK(write(fd, bad[i], sizeof(bad[i])) == -1 && errno == EINVAL);
	command(fd, 0x0c03, event, 7);
	CHECK(ioctl(fd, COMPAT, 0) == -1 && errno == EBUSY);
	command(fd, 0x1001, event, 15);
	printf("HCI version=%u\n", event[7]);
	command(fd, 0x1003, event, 15);
	CHECK((event[11] & 0x60) == (compat ? 0x40 : 0x60));
	if (compat) {
		command(fd, 0x0c14, event, 255);
		CHECK(!memcmp(event + 7, "ePass Next BLE", 14));
	}
	command(fd, 0x2002, event, 10);
	CHECK(event[7] || event[8]);
	CHECK(event[9]);
	printf("LE ACL=%u credits=%u\n", event[7] + 256 * event[8], event[9]);
	CHECK(read(fd, event, sizeof(event)) == -1 && errno == EAGAIN);
	if (expire) {
		sleep(6);
		CHECK(read(fd, event, sizeof(event)) == -1 && errno == ESTALE);
	}
	CHECK(close(fd) == 0);
}

int main(void)
{
	setbuf(stdout, NULL);
	session(0, 0);
	sleep(1);
	session(1, 1);
	sleep(1);
	session(0, 0);
	puts("HCI lease, framing, compatibility and recovery passed");
	return EXIT_SUCCESS;
}
