/* Offline microbenchmark only. No libusb, disk I/O or sleep in timed region. */
#include "dbx_stream.h"
#include <stdio.h>
#include <stdlib.h>

int main(void) {
    dbx_rx *rx = calloc(1, sizeof *rx);
    if (!rx || dbx_rx_init(rx, NULL, NULL, 65536)) return 2;
    unsigned char buf[32768] = {0};
    rx->buf_len = sizeof buf;
    const int n = 100000;
    printf("trace_bytes=%zu\n", sizeof(rx->trace));
    for (int j=0; j<6; ++j) {
        int64_t start = dbx_clock_boottime_ns();
        for (int i=0; i<n; ++i) {
            dbx_rx_on_samples(buf, sizeof buf, rx);
            atomic_store(&rx->ring.rd, atomic_load(&rx->ring.wr));
        }
        printf("batch %d %.2f ns/callback\n", j, (dbx_clock_boottime_ns()-start)/(double)n);
    }
    int ok = rx->drop_bytes == 0 && rx->bytes_delivered == 6LL*n*sizeof buf;
    dbx_rx_destroy(rx);
    free(rx);
    return !ok;
}
