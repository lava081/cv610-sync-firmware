/* SPDX-License-Identifier: MIT */
#ifndef CAM_RTSP_CONTROL_H
#define CAM_RTSP_CONTROL_H
#include <stddef.h>
struct rtsp_server;
/* Request body is bounded to 1024 bytes, NUL terminated, length excludes NUL.
 * Handler validates the entire request before changing state; returns RTSP code.
 * Response is NUL terminated JSON. No socket or shell operations in handlers.
 * Flushed runs only after a successful SET response is fully sent to the socket;
 * use it to commit deferred restart/reload actions. Disconnect cancels this hook.
 */
typedef int (*rtsp_control_handler)(void *context,const char *method,const char *body,
                                  size_t length,char *output,size_t capacity);
typedef int (*rtsp_control_authorizer)(void *context,const char *token);
void rtsp_set_control_authorizer(struct rtsp_server *server,rtsp_control_authorizer authorizer);
typedef void (*rtsp_control_flushed)(void *context);
void rtsp_set_control_cancel(struct rtsp_server *server,rtsp_control_flushed cancelled);
void rtsp_set_control(struct rtsp_server *server,rtsp_control_handler handler,
                      rtsp_control_flushed flushed,void *context);
#endif
