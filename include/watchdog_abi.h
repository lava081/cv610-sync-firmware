/* SPDX-License-Identifier: MIT */
#ifndef CAMERA_WATCHDOG_ABI_H
#define CAMERA_WATCHDOG_ABI_H
#include <linux/watchdog.h>
#include <sys/ioctl.h>
/* Both the original ot_wdt ioctl dispatch table and open_wdt ot_wtdg.h use
 * these vendor commands. Linux WDIOC_SETOPTIONS/KEEPALIVE encode different
 * direction bits and are rejected by the OSAL exact-command dispatcher. */
#define CAM_WDIOC_SETOPTIONS _IOWR('W', 4, unsigned int)
#define CAM_WDIOC_KEEPALIVE _IO('W', 5)
_Static_assert(CAM_WDIOC_SETOPTIONS == 0xc0045704UL, "vendor watchdog SETOPTIONS ABI");
_Static_assert(CAM_WDIOC_KEEPALIVE == 0x00005705UL, "vendor watchdog KEEPALIVE ABI");
#endif
