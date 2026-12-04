#include <stddef.h>
#include "ota_uapi.h"
#include "k230_ota.h"
#include "k230_ota_ioctl_abi.h"

#define CHECK_IOC(name) _Static_assert(OTA_IOC_##name == K230_OTA_IOC_##name, #name " ioctl mismatch")
CHECK_IOC(GET_INFO);
CHECK_IOC(BEGIN);
CHECK_IOC(ABORT);
CHECK_IOC(VERIFY_COMMIT);
CHECK_IOC(CONFIRM_BOOT);
CHECK_IOC(ROLLBACK);
CHECK_IOC(GET_PROGRESS);
CHECK_IOC(SET_PUBKEY);
CHECK_IOC(REBOOT);
CHECK_IOC(FS_LOCK);
CHECK_IOC(FS_UNLOCK);
CHECK_IOC(FS_REVERT_DONE);

#define CHECK_LAYOUT(hal, kernel, member) \
    _Static_assert(offsetof(hal, member) == offsetof(struct kernel, member), #kernel "." #member " offset mismatch")
#define CHECK_SIZE(hal, kernel) \
    _Static_assert(sizeof(hal) == sizeof(struct kernel), #kernel " size mismatch")
CHECK_SIZE(k230_ota_slot_info_t, ota_ioc_slot_info);
CHECK_LAYOUT(k230_ota_slot_info_t, ota_ioc_slot_info, manifest_sha256);
CHECK_LAYOUT(k230_ota_slot_info_t, ota_ioc_slot_info, fw_ver_str);
CHECK_SIZE(k230_ota_info_t, ota_ioc_info);
CHECK_LAYOUT(k230_ota_info_t, ota_ioc_info, slots);
CHECK_LAYOUT(k230_ota_info_t, ota_ioc_info, fs_flags);
CHECK_SIZE(k230_ota_opts_t, ota_ioc_begin);
CHECK_LAYOUT(k230_ota_opts_t, ota_ioc_begin, total_size);
CHECK_LAYOUT(k230_ota_opts_t, ota_ioc_begin, fw_ver_str);
CHECK_SIZE(k230_ota_progress_t, ota_ioc_progress);
CHECK_LAYOUT(k230_ota_progress_t, ota_ioc_progress, target_slot);
CHECK_SIZE(k230_ota_commit_result_t, ota_ioc_result);
CHECK_LAYOUT(k230_ota_commit_result_t, ota_ioc_result, flags);
