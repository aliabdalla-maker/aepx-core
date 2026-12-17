/* Minimal, dependency-free HTTP server + "resolve alias via Docker's embedded DNS,
 * then fetch over TCP" client, built FROM SCRATCH (no registry pulls needed) so it
 * can run as a real container in this sandbox, whose network egress blocks Docker Hub.
 *
 * Modes:
 *   tool serve <port>                  -- serve CONTENT (env var) on TCP <port> forever
 *   tool fetch <hostname> <port>       -- resolve <hostname> via the container's own
 *                                          /etc/resolv.conf nameserver (Docker's embedded
 *                                          DNS on a user-defined bridge network, normally
 *                                          127.0.0.11) using a raw UDP DNS query, then
 *                                          open a TCP connection to the resolved address
 *                                          and print whatever the server sends back.
 *                                          On any failure (NXDOMAIN, connect refused,
 *                                          timeout) it prints "FETCH-FAILED: <reason>"
 *                                          and exits 1, so the property under test --
 *                                          "does this alias resolve to exactly the
 *                                          container that is supposed to answer for it"
 *                                          -- is a plain, deterministic pass/fail.
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <netinet/in.h>
#include <arpa/inet.h>

static int read_resolver(char *ip_out, size_t ip_out_sz) {
    FILE *f = fopen("/etc/resolv.conf", "r");
    if (!f) return -1;
    char line[256];
    int found = 0;
    while (fgets(line, sizeof(line), f)) {
        char ip[64];
        if (sscanf(line, "nameserver %63s", ip) == 1) {
            strncpy(ip_out, ip, ip_out_sz - 1);
            ip_out[ip_out_sz - 1] = 0;
            found = 1;
            break;
        }
    }
    fclose(f);
    return found ? 0 : -1;
}

/* Build a minimal DNS A-record query for `name` into buf, return its length. */
static int build_query(const char *name, unsigned char *buf) {
    unsigned char *p = buf;
    unsigned short id = (unsigned short)(getpid() & 0xffff);
    *p++ = id >> 8; *p++ = id & 0xff;
    *p++ = 0x01; *p++ = 0x00;  /* standard query, recursion desired */
    *p++ = 0x00; *p++ = 0x01;  /* qdcount = 1 */
    *p++ = 0x00; *p++ = 0x00;  /* ancount */
    *p++ = 0x00; *p++ = 0x00;  /* nscount */
    *p++ = 0x00; *p++ = 0x00;  /* arcount */

    char tmp[256];
    strncpy(tmp, name, sizeof(tmp) - 1);
    tmp[sizeof(tmp) - 1] = 0;
    char *label = strtok(tmp, ".");
    while (label) {
        size_t len = strlen(label);
        *p++ = (unsigned char)len;
        memcpy(p, label, len);
        p += len;
        label = strtok(NULL, ".");
    }
    *p++ = 0x00;              /* root label */
    *p++ = 0x00; *p++ = 0x01; /* qtype = A */
    *p++ = 0x00; *p++ = 0x01; /* qclass = IN */
    return (int)(p - buf);
}

/* Parse the first A-record answer out of a DNS response, if any. Returns 0 on
 * success with ip_out filled ("a.b.c.d"), -1 if no A record was found (e.g. NXDOMAIN). */
static int parse_answer(unsigned char *buf, int len, char *ip_out) {
    if (len < 12) return -1;
    int ancount = (buf[6] << 8) | buf[7];
    int rcode = buf[3] & 0x0f;
    if (rcode != 0) return -1; /* NXDOMAIN or other error */
    if (ancount < 1) return -1;

    int pos = 12;
    /* skip question section: one name + qtype(2) + qclass(2) */
    while (pos < len && buf[pos] != 0) {
        if ((buf[pos] & 0xc0) == 0xc0) { pos += 2; goto qdone; }
        pos += buf[pos] + 1;
    }
    pos += 1;
qdone:
    pos += 4;

    for (int i = 0; i < ancount && pos < len; i++) {
        if ((buf[pos] & 0xc0) == 0xc0) pos += 2;
        else { while (pos < len && buf[pos] != 0) pos += buf[pos] + 1; pos += 1; }
        if (pos + 10 > len) return -1;
        int type = (buf[pos] << 8) | buf[pos+1];
        int rdlen = (buf[pos+8] << 8) | buf[pos+9];
        pos += 10;
        if (type == 1 && rdlen == 4) {
            snprintf(ip_out, 16, "%d.%d.%d.%d", buf[pos], buf[pos+1], buf[pos+2], buf[pos+3]);
            return 0;
        }
        pos += rdlen;
    }
    return -1;
}

static int resolve(const char *name, char *ip_out) {
    char resolver_ip[64];
    if (read_resolver(resolver_ip, sizeof(resolver_ip)) != 0) {
        fprintf(stderr, "no resolver found in /etc/resolv.conf\n");
        return -1;
    }
    int sock = socket(AF_INET, SOCK_DGRAM, 0);
    if (sock < 0) return -1;
    struct timeval tv = {3, 0};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(53);
    inet_pton(AF_INET, resolver_ip, &addr.sin_addr);

    unsigned char query[512];
    int qlen = build_query(name, query);
    if (sendto(sock, query, qlen, 0, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        close(sock);
        return -1;
    }
    unsigned char resp[512];
    int rlen = recvfrom(sock, resp, sizeof(resp), 0, NULL, NULL);
    close(sock);
    if (rlen < 0) {
        fprintf(stderr, "dns query timed out (resolver %s)\n", resolver_ip);
        return -1;
    }
    return parse_answer(resp, rlen, ip_out);
}

static int do_serve(int port) {
    int sock = socket(AF_INET, SOCK_STREAM, 0);
    int one = 1;
    setsockopt(sock, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = INADDR_ANY;
    addr.sin_port = htons(port);
    if (bind(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) { perror("bind"); return 1; }
    if (listen(sock, 16) < 0) { perror("listen"); return 1; }

    const char *content = getenv("CONTENT");
    if (!content) content = "DEFAULT-CONTENT";
    char body[512];
    snprintf(body, sizeof(body), "%s", content);
    char resp[768];
    int blen = (int)strlen(body);
    int rlen = snprintf(resp, sizeof(resp),
        "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s",
        blen, body);

    fprintf(stderr, "serving '%s' on :%d\n", content, port);
    fflush(stderr);
    for (;;) {
        int c = accept(sock, NULL, NULL);
        if (c < 0) continue;
        char buf[1024];
        read(c, buf, sizeof(buf)); /* discard request */
        write(c, resp, rlen);
        close(c);
    }
    return 0;
}

static int do_fetch(const char *hostname, int port) {
    char ip[16];
    if (resolve(hostname, ip) != 0) {
        printf("FETCH-FAILED: could not resolve %s\n", hostname);
        return 1;
    }
    fprintf(stderr, "resolved %s -> %s\n", hostname, ip);

    int sock = socket(AF_INET, SOCK_STREAM, 0);
    struct timeval tv = {3, 0};
    setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons(port);
    inet_pton(AF_INET, ip, &addr.sin_addr);

    if (connect(sock, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        printf("FETCH-FAILED: connect to %s (%s:%d) refused: %s\n", hostname, ip, port, strerror(errno));
        return 1;
    }
    const char *req = "GET / HTTP/1.0\r\n\r\n";
    write(sock, req, strlen(req));
    char buf[2048];
    int n = read(sock, buf, sizeof(buf) - 1);
    close(sock);
    if (n <= 0) {
        printf("FETCH-FAILED: no response from %s\n", hostname);
        return 1;
    }
    buf[n] = 0;
    /* print only the body (after the blank line) for easy assertions */
    char *body = strstr(buf, "\r\n\r\n");
    printf("FETCH-OK from %s (%s): %s\n", hostname, ip, body ? body + 4 : buf);
    return 0;
}

int main(int argc, char **argv) {
    if (argc >= 3 && strcmp(argv[1], "serve") == 0) {
        return do_serve(atoi(argv[2]));
    }
    if (argc >= 4 && strcmp(argv[1], "fetch") == 0) {
        return do_fetch(argv[2], atoi(argv[3]));
    }
    fprintf(stderr, "usage: %s serve <port> | fetch <hostname> <port>\n", argv[0]);
    return 2;
}
