#include "../platform.h"
#include "st_internal.h"

#include <arpa/inet.h>
#include <errno.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netdb.h>
#include <pthread.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#include <dns_sd.h>
#include <pthread/qos.h>

#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <SystemConfiguration/SystemConfiguration.h>

// ---- Logging -----------------------------------------------------------------------------

static pthread_mutex_t log_mutex = PTHREAD_MUTEX_INITIALIZER;

void st_log(const uint8_t *text, size_t len) {
    if (!text) len = 0;
    if (len > SIZE_MAX - 16) return;
    struct timeval now;
    gettimeofday(&now, NULL);
    struct tm local;
    localtime_r(&now.tv_sec, &local);
    char stamp[16];
    snprintf(stamp, sizeof(stamp), "%02d:%02d:%02d.%03d", local.tm_hour, local.tm_min, local.tm_sec,
             (int)(now.tv_usec / 1000));
    size_t total = 16 + len;
    char stack_line[512];
    char *line = total <= sizeof(stack_line) ? stack_line : malloc(total);
    if (!line) return;
    line[0] = '[';
    memcpy(line + 1, stamp, 12);
    line[13] = ']';
    line[14] = ' ';
    if (len) memcpy(line + 15, text, len);
    line[15 + len] = '\n';
    pthread_mutex_lock(&log_mutex);
    ssize_t ignored = write(STDERR_FILENO, line, total);
    (void)ignored;
    pthread_mutex_unlock(&log_mutex);
    if (line != stack_line) free(line);
}

void st_logf(const char *format, ...) {
    va_list args;
    va_start(args, format);
    char stack_text[1024];
    va_list copy;
    va_copy(copy, args);
    int length = vsnprintf(stack_text, sizeof(stack_text), format, args);
    va_end(args);
    if (length < 0) {
        va_end(copy);
        return;
    }
    if ((size_t)length < sizeof(stack_text)) {
        va_end(copy);
        st_log((const uint8_t *)stack_text, (size_t)length);
        return;
    }
    char *text = malloc((size_t)length + 1);
    if (text) {
        vsnprintf(text, (size_t)length + 1, format, copy);
        st_log((const uint8_t *)text, (size_t)length);
        free(text);
    }
    va_end(copy);
}

void st_wipe(void *data, size_t len) {
    if (data && len) memset_s(data, len, 0, len);
}

size_t st_put_bytes(const uint8_t *data, size_t len, uint8_t *out, size_t cap) {
    if (out && cap && len && data) memcpy(out, data, len < cap ? len : cap);
    return len;
}

// ---- Main loop ---------------------------------------------------------------------------

static NSApplication *main_application = nil;

void st_main_run(void) {
    @autoreleasepool {
        NSApplication *application = [NSApplication sharedApplication];
        main_application = application;
        [application setActivationPolicy:NSApplicationActivationPolicyProhibited];
        [application run];
    }
}

void st_main_quit(void) {
    dispatch_async(dispatch_get_main_queue(), ^{
        @autoreleasepool {
            NSApplication *application = main_application ?: [NSApplication sharedApplication];
            [application stop:nil];
            NSEvent *event = [NSEvent otherEventWithType:NSEventTypeApplicationDefined
                                                location:NSZeroPoint
                                           modifierFlags:0
                                               timestamp:0
                                            windowNumber:0
                                                 context:nil
                                                 subtype:0
                                                   data1:0
                                                   data2:0];
            [application postEvent:event atStart:YES];
        }
    });
}

uint64_t st_now_us(void) {
    return (uint64_t)clock_gettime_nsec_np(CLOCK_UPTIME_RAW) / 1000;
}

// ---- Bonjour -----------------------------------------------------------------------------

@interface StAdvertiser : NSObject {
@public
    DNSServiceRef _ref;
    dispatch_queue_t _queue;
}
@end

@implementation StAdvertiser
@end

static void DNSSD_API advertise_reply(DNSServiceRef sdRef, DNSServiceFlags flags, DNSServiceErrorType errorCode,
                                      const char *name, const char *regtype, const char *domain, void *context) {
    (void)sdRef;
    (void)flags;
    (void)name;
    (void)regtype;
    (void)domain;
    (void)context;
    if (errorCode != kDNSServiceErr_NoError) {
        st_logf("st_advertise: DNSServiceRegister callback failed: %d", (int)errorCode);
    }
}

static NSData *nul_terminated(const uint8_t *bytes, size_t len, const char *what) {
    if (!bytes || len == 0 || memchr(bytes, 0, len)) {
        st_logf("st_advertise: invalid %s", what);
        return nil;
    }
    NSMutableData *data = [NSMutableData dataWithBytes:bytes length:len];
    if (!data) {
        st_logf("st_advertise: out of memory");
        return nil;
    }
    uint8_t zero = 0;
    [data appendBytes:&zero length:1];
    return data;
}

static NSData *txt_record(const uint8_t *txt, size_t len) {
    NSMutableData *record = [NSMutableData data];
    if (!record) return nil;
    if (len == 0) return record;
    if (!txt) {
        st_logf("st_advertise: null TXT data");
        return nil;
    }
    size_t start = 0;
    for (size_t i = 0; i <= len; i++) {
        if (i != len && txt[i] != '\n') continue;
        size_t end = i;
        if (end > start && txt[end - 1] == '\r') end--;
        size_t line_len = end - start;
        if (line_len > 255) {
            st_logf("st_advertise: TXT entry longer than 255 bytes");
            return nil;
        }
        if (line_len > 0) {
            uint8_t length_byte = (uint8_t)line_len;
            [record appendBytes:&length_byte length:1];
            [record appendBytes:txt + start length:line_len];
            if (record.length > 65535) {
                st_logf("st_advertise: TXT record too large");
                return nil;
            }
        }
        start = i + 1;
    }
    return record;
}

StHandle st_advertise(const uint8_t *name, size_t name_len, const uint8_t *type, size_t type_len, uint16_t port,
                      const uint8_t *txt, size_t txt_len) {
    @autoreleasepool {
        NSData *name_data = nul_terminated(name, name_len, "service name");
        NSData *type_data = nul_terminated(type, type_len, "service type");
        if (!name_data || !type_data) return 0;
        NSData *record = txt_record(txt, txt_len);
        if (!record) return 0;

        StAdvertiser *advertiser = [[StAdvertiser alloc] init];
        dispatch_queue_t queue = dispatch_queue_create("com.andresmarpz.sidetab.bonjour", DISPATCH_QUEUE_SERIAL);
        if (!queue) {
            st_logf("st_advertise: could not create dispatch queue");
            return 0;
        }
        advertiser->_queue = queue;
        DNSServiceErrorType result = DNSServiceRegister(&advertiser->_ref, 0, kDNSServiceInterfaceIndexAny,
            (const char *)name_data.bytes, (const char *)type_data.bytes, NULL, NULL, htons(port),
            (uint16_t)record.length, record.length ? record.bytes : NULL, advertise_reply,
            (__bridge void *)advertiser);
        if (result != kDNSServiceErr_NoError) {
            st_logf("st_advertise: DNSServiceRegister failed: %d", (int)result);
            return 0;
        }
        result = DNSServiceSetDispatchQueue(advertiser->_ref, queue);
        if (result != kDNSServiceErr_NoError) {
            st_logf("st_advertise: DNSServiceSetDispatchQueue failed: %d", (int)result);
            DNSServiceRefDeallocate(advertiser->_ref);
            advertiser->_ref = NULL;
            return 0;
        }
        return (StHandle)(uintptr_t)(__bridge_retained void *)advertiser;
    }
}

void st_advertise_stop(StHandle handle) {
    if (!handle) return;
    @autoreleasepool {
        StAdvertiser *advertiser = (__bridge_transfer StAdvertiser *)(void *)(uintptr_t)handle;
        dispatch_queue_t queue = advertiser->_queue;
        dispatch_sync(queue, ^{
            if (advertiser->_ref) {
                DNSServiceRefDeallocate(advertiser->_ref);
                advertiser->_ref = NULL;
            }
        });
        // Drain a callback that was already queued before deallocation.
        dispatch_sync(queue, ^{});
    }
}

void st_advertise_stop_async(StHandle handle) {
    if (!handle) return;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        st_advertise_stop(handle);
    });
}

// ---- Computer ----------------------------------------------------------------------------

size_t st_interfaces(uint8_t *out, size_t cap) {
    struct ifaddrs *list = NULL;
    if (getifaddrs(&list) != 0) {
        st_logf("st_interfaces: getifaddrs failed: %s", strerror(errno));
        return 0;
    }
    size_t length = 0, capacity = 0;
    uint8_t *buffer = NULL;
    for (struct ifaddrs *ifa = list; ifa; ifa = ifa->ifa_next) {
        if (!ifa->ifa_addr) continue;
        if (ifa->ifa_addr->sa_family != AF_INET && ifa->ifa_addr->sa_family != AF_INET6) continue;
        if (!(ifa->ifa_flags & IFF_UP) || !(ifa->ifa_flags & IFF_RUNNING)) continue;
        char host[NI_MAXHOST];
        if (getnameinfo(ifa->ifa_addr, ifa->ifa_addr->sa_len, host, sizeof(host), NULL, 0, NI_NUMERICHOST) != 0) {
            st_logf("st_interfaces: getnameinfo failed for %s", ifa->ifa_name);
            continue;
        }
        char line[1280];
        int written = snprintf(line, sizeof(line), "%s %s %d\n", ifa->ifa_name, host,
                               (ifa->ifa_flags & IFF_LOOPBACK) ? 1 : 0);
        if (written < 0 || (size_t)written >= sizeof(line)) {
            st_logf("st_interfaces: address line too long for %s", ifa->ifa_name);
            continue;
        }
        size_t need = length + (size_t)written;
        if (need > capacity) {
            size_t grown = capacity ? capacity : 256;
            while (grown < need) grown *= 2;
            uint8_t *resized = realloc(buffer, grown);
            if (!resized) {
                st_logf("st_interfaces: out of memory");
                free(buffer);
                freeifaddrs(list);
                return 0;
            }
            buffer = resized;
            capacity = grown;
        }
        memcpy(buffer + length, line, (size_t)written);
        length = need;
    }
    freeifaddrs(list);
    if (out && cap && length) memcpy(out, buffer, length < cap ? length : cap);
    free(buffer);
    return length;
}

static size_t cfstring_utf8(CFStringRef string, uint8_t *out, size_t cap) {
    CFIndex length = CFStringGetLength(string);
    CFIndex max = CFStringGetMaximumSizeForEncoding(length, kCFStringEncodingUTF8);
    if (max < 0) return 0;
    size_t buffer_size = (size_t)max + 1;
    char stack_buffer[256];
    char *buffer = buffer_size <= sizeof(stack_buffer) ? stack_buffer : malloc(buffer_size);
    if (!buffer) {
        st_logf("st_host_name: out of memory");
        return 0;
    }
    size_t result = 0;
    if (CFStringGetCString(string, buffer, (CFIndex)buffer_size, kCFStringEncodingUTF8)) {
        result = strlen(buffer);
        st_put_bytes((const uint8_t *)buffer, result, out, cap);
    } else {
        st_logf("st_host_name: could not encode computer name as UTF-8");
    }
    if (buffer != stack_buffer) free(buffer);
    return result;
}

size_t st_host_name(uint8_t *out, size_t cap) {
    CFStringRef name = SCDynamicStoreCopyComputerName(NULL, NULL);
    if (name) {
        size_t length = cfstring_utf8(name, out, cap);
        CFRelease(name);
        if (length > 0) return length;
    }
    st_logf("st_host_name: SCDynamicStoreCopyComputerName returned no name; using host name");
    char host[256];
    if (gethostname(host, sizeof(host)) != 0) {
        st_logf("st_host_name: gethostname failed: %s", strerror(errno));
        return 0;
    }
    host[sizeof(host) - 1] = '\0';
    return st_put_bytes((const uint8_t *)host, strlen(host), out, cap);
}

size_t st_data_dir(uint8_t *out, size_t cap) {
    @autoreleasepool {
        NSArray<NSString *> *paths = NSSearchPathForDirectoriesInDomains(NSApplicationSupportDirectory,
                                                                          NSUserDomainMask, YES);
        NSString *base = paths.firstObject;
        if (!base) base = [NSHomeDirectory() stringByAppendingPathComponent:@"Library/Application Support"];
        if (!base) {
            st_logf("st_data_dir: could not locate Application Support");
            return 0;
        }
        NSString *directory = [base stringByAppendingPathComponent:@"Sidetab"];
        if (!directory) {
            st_logf("st_data_dir: could not build data directory path");
            return 0;
        }
        const char *utf8 = directory.UTF8String;
        if (!utf8) {
            st_logf("st_data_dir: could not encode data directory as UTF-8");
            return 0;
        }
        return st_put_bytes((const uint8_t *)utf8, strlen(utf8), out, cap);
    }
}

uint32_t st_permissions(uint32_t request) {
    uint32_t result = 0;
    BOOL capture = request == 1 ? CGRequestScreenCaptureAccess() : CGPreflightScreenCaptureAccess();
    if (capture) result |= ST_CAN_CAPTURE;
    if (AXIsProcessTrusted()) result |= ST_CAN_INPUT;
    CFStringRef domain = CFSTR("com.apple.sharingd");
    CFPreferencesAppSynchronize(domain);
    CFPropertyListRef mode = CFPreferencesCopyAppValue(CFSTR("DiscoverableMode"), domain);
    if (mode) {
        if (CFGetTypeID(mode) == CFStringGetTypeID() &&
            CFStringCompare((CFStringRef)mode, CFSTR("Everyone"), 0) == kCFCompareEqualTo) {
            result |= ST_AIRDROP_EVERYONE;
        }
        CFRelease(mode);
    }
    return result;
}

// ---- CPU scheduling ----------------------------------------------------------------------

static _Thread_local uint32_t thread_role_current = ST_THREAD_ROLE_NORMAL;
static _Thread_local qos_class_t thread_role_base_qos = QOS_CLASS_DEFAULT;
static _Thread_local int thread_role_base_relpri = 0;
static _Thread_local int thread_role_base_valid = 0;

uint32_t st_mac_thread_role_current(void) {
    return thread_role_current;
}

void st_thread_role(uint32_t role) {
    if (role > ST_THREAD_ROLE_CAPTURE) {
        st_logf("st_thread_role: unknown role %u", role);
        return;
    }
    if (role == thread_role_current) return;
    if (role == ST_THREAD_ROLE_NORMAL) {
        if (thread_role_current != ST_THREAD_ROLE_NORMAL && thread_role_base_valid) {
            int err = pthread_set_qos_class_self_np(thread_role_base_qos, thread_role_base_relpri);
            if (err != 0) st_logf("st_thread_role: restore QoS failed: %s", strerror(err));
        }
        thread_role_base_valid = 0;
        thread_role_current = ST_THREAD_ROLE_NORMAL;
        return;
    }
    if (!thread_role_base_valid) {
        qos_class_t qos = QOS_CLASS_DEFAULT;
        int relpri = 0;
        if (pthread_get_qos_class_np(pthread_self(), &qos, &relpri) == 0) {
            thread_role_base_qos = qos;
            thread_role_base_relpri = relpri;
            thread_role_base_valid = 1;
        }
    }
    int err = pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
    if (err != 0) st_logf("st_thread_role: set QoS failed: %s", strerror(err));
    thread_role_current = role;
}

void st_remove_gpu_profile(void) {}

uint32_t st_test_thread_qos(void) {
    qos_class_t qos = QOS_CLASS_UNSPECIFIED;
    int relpri = 0;
    if (pthread_get_qos_class_np(pthread_self(), &qos, &relpri) != 0) return 0u;
    return (uint32_t)qos;
}

// ---- System events -----------------------------------------------------------------------

static StHandle watch_queue = 0;
static dispatch_source_t sigterm_source = nil;
static dispatch_source_t sigint_source = nil;
static id<NSObject> front_observer = nil;

static void post_front_app(NSRunningApplication *app) {
    NSString *name = app.localizedName ?: @"";
    NSString *bundle = app.bundleIdentifier ?: @"";
    NSData *payload = [[NSString stringWithFormat:@"%@\n%@", name, bundle] dataUsingEncoding:NSUTF8StringEncoding];
    if (!payload) {
        st_logf("st_watch_system: could not encode frontmost application");
        return;
    }
    StHandle bytes = st_bytes_new(payload.bytes, payload.length);
    if (!bytes) {
        st_logf("st_watch_system: could not allocate frontmost application event");
        return;
    }
    StEvent event = {0};
    event.kind = ST_EVENT_FRONT_APP;
    event.handle = bytes;
    st_queue_post(watch_queue, &event);
}

void st_watch_system(StHandle queue) {
    if (!queue) {
        st_logf("st_watch_system: null queue");
        return;
    }
    static dispatch_once_t once;
    dispatch_once(&once, ^{
        watch_queue = queue;
        signal(SIGPIPE, SIG_IGN);
        signal(SIGTERM, SIG_IGN);
        signal(SIGINT, SIG_IGN);
        sigterm_source = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        if (sigterm_source) {
            dispatch_source_set_event_handler(sigterm_source, ^{
                st_logf("received SIGTERM");
                StEvent event = {0};
                event.kind = ST_EVENT_QUIT;
                st_queue_post(watch_queue, &event);
            });
            dispatch_resume(sigterm_source);
        } else {
            st_logf("st_watch_system: could not create SIGTERM source");
        }
        sigint_source = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
        if (sigint_source) {
            dispatch_source_set_event_handler(sigint_source, ^{
                st_logf("received SIGINT");
                StEvent event = {0};
                event.kind = ST_EVENT_QUIT;
                st_queue_post(watch_queue, &event);
            });
            dispatch_resume(sigint_source);
        } else {
            st_logf("st_watch_system: could not create SIGINT source");
        }
        void (^install_observer)(void) = ^{
            @autoreleasepool {
                front_observer = [[NSWorkspace sharedWorkspace].notificationCenter
                    addObserverForName:NSWorkspaceDidActivateApplicationNotification
                                object:nil
                                 queue:[NSOperationQueue mainQueue]
                            usingBlock:^(NSNotification *note) {
                                @autoreleasepool {
                                    NSRunningApplication *app = note.userInfo[NSWorkspaceApplicationKey];
                                    post_front_app(app);
                                }
                            }];
                if (!front_observer) st_logf("st_watch_system: could not observe frontmost application");
                post_front_app([NSWorkspace sharedWorkspace].frontmostApplication);
            }
        };
        if (pthread_main_np()) install_observer();
        else dispatch_async(dispatch_get_main_queue(), install_observer);
    });
}

void st_perf_record(uint32_t stage, uint32_t encoder_id, uint64_t us) {
    (void)stage;
    (void)encoder_id;
    (void)us;
}

size_t st_perf_drain(StPerfSample *out, size_t cap) {
    (void)out;
    (void)cap;
    return 0;
}

void st_streaming(uint32_t active) {
    @autoreleasepool {
        static NSLock *lock = nil;
        static id<NSObject> activity = nil;
        static NSInteger references = 0;
        static dispatch_once_t once;
        dispatch_once(&once, ^{
            lock = [[NSLock alloc] init];
        });
        [lock lock];
        BOOL was_streaming = references > 0;
        if (active) references += 1;
        else if (references > 0) references -= 1;
        BOOL streaming = references > 0;
        if (!activity || streaming != was_streaming) {
            // Idle: no App Nap, so a tablet can connect at any time, but the Mac may still go to sleep.
            NSActivityOptions options = streaming ? (NSActivityUserInitiated | NSActivityLatencyCritical)
                                                  : NSActivityUserInitiatedAllowingIdleSystemSleep;
            id<NSObject> next = [[NSProcessInfo processInfo]
                beginActivityWithOptions:options
                                  reason:streaming ? @"Streaming to a tablet" : @"Waiting for a tablet"];
            if (!next) st_logf("st_streaming: beginActivityWithOptions returned nil");
            if (activity) [[NSProcessInfo processInfo] endActivity:activity];
            activity = next;
        }
        [lock unlock];
    }
}
