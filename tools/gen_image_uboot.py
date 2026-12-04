#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os, sys, argparse

from pathlib import Path

import image_tools

sdk_root_dir = image_tools.get_validated_env_path("SDK_SRC_ROOT_DIR")
kconfig = image_tools.parse_kconfig(os.path.join(sdk_root_dir, ".config"))

sdk_build_images_dir = image_tools.get_validated_env_path("SDK_BUILD_IMAGES_DIR")
uboot_generate_images_dir = Path(sdk_build_images_dir) / "uboot"

os.makedirs(uboot_generate_images_dir, exist_ok = True)

def generate_uboot_spl_bin(spl_path):
    if not Path(spl_path).exists():
        print(f"U-Boot SPL Binary ({spl_path}) not exists")
        sys.exit(1)

    try:
        spl_secure_boot_type, spl_secure_boot_config = image_tools.resolve_secure_boot_stage_settings(
            kconfig,
            "CONFIG_SECURE_BOOT_SPL_ENABLE",
            "CONFIG_SECURE_BOOT_SPL_TYPE",
        )
    except Exception as e:
        print(f"An error occurred: {e}")
        sys.exit(1)

    uboot_spl_output_file = Path(uboot_generate_images_dir) / "fn_u-boot-spl.bin"

    if not image_tools.generate_k230_image(
        spl_path,
        uboot_spl_output_file,
        spl_secure_boot_type,
        spl_secure_boot_config,
        use_rom_iv=True,
        config_stage="spl",
    ):
        print("U-Boot generate SPL image failed")
        sys.exit(1)

    uboot_spl_swap_output_file = Path(uboot_generate_images_dir) / "swap_fn_u-boot-spl.bin"
    image_tools.swap_bytes_in_file(uboot_spl_output_file, uboot_spl_swap_output_file)

    print(f"Generate U-Boot SPL Done.")

def main():
    parser = argparse.ArgumentParser(description="UBOOT Generate Image Script")
    parser.add_argument("-s", "--spl", required=True, type=str, help="UBOOT SPL Binary Path")
    args = parser.parse_args()

    generate_uboot_spl_bin(args.spl)

if __name__ == "__main__":
    main()
