/* Preloaded into every program of the broker: TCP segments that fit the smallest path of the pod network. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>

int socket(int domain, int type, int protocol)
{
	static int (*libc_socket)(int, int, int);
	/* The pod network's MTU changes between 9000 and 1500 under open connections; a packet of 1450 always fits. */
	int fd, segment = 1398;

	if (!libc_socket)
		libc_socket = dlsym(RTLD_NEXT, "socket");
	fd = libc_socket(domain, type, protocol);
	if (fd >= 0 && (domain == AF_INET || domain == AF_INET6) && (type & 0xf) == SOCK_STREAM)
		setsockopt(fd, IPPROTO_TCP, TCP_MAXSEG, &segment, sizeof(segment));
	return fd;
}
