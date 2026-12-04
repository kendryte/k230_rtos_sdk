#!/bin/bash

source ${SDK_SRC_ROOT_DIR}/.config

gen_repo_info()
{
	pushd ${SDK_SRC_ROOT_DIR} > /dev/null

	input_data=`repo info`
	temp_file=${SDK_BUILD_DIR}/repo_info.tmp

	> $temp_file
	# Process the input data
	echo "$input_data" | awk '
	/^Project:/ {project=$2}
	/Current revision:/ {
		revision=$3
		# Extract last segment of the project path
		split(project, parts, "/")
		last_segment=parts[length(parts)]
		print last_segment "=" revision >> "'$temp_file'"
	}'

	sed 's/-/_/g' $temp_file > $repo_info_file

    echo "Build time $(date)" >> $repo_info_file

	popd > /dev/null
}

gen_image()
{
	local config="$1";
	local image="$2";
	local generated_image;
	local generated_image_name;
	local extension;

    # Do not allow a failed generator invocation to reuse an image from an
    # earlier build.
    rm -f "${SDK_BUILD_DIR}/sysimage-sdcard.kdimg" \
        "${SDK_BUILD_DIR}/sysimage-sdcard.img" \
        "${SDK_BUILD_DIR}/sysimage-spinand.kdimg" \
        "${SDK_BUILD_DIR}/sysimage-spinor.kdimg" \
        "${SDK_BUILD_DIR}/sysimage-spinor.bin"

    # An MMC .img comes with a .kdimg of the same layout for burning tools.
    if ! CONFIG_BOARD="${CONFIG_BOARD}" python3 "${SDK_TOOLS_DIR}/genimage.py" --rootpath "${SDK_BUILD_IMAGES_DIR}" --outputpath "${SDK_BUILD_DIR}" --config "${config}"; then
        echo "Error: Image generation failed for config ${config}!"
        return 1
    fi

    # Find the primary image: MMC uses .img (with a companion .kdimg), SPI flash uses .kdimg
    generated_image=
    for generated_image_name in sysimage-sdcard.img sysimage-spinand.kdimg sysimage-spinor.kdimg; do
        if [ -f "${SDK_BUILD_DIR}/${generated_image_name}" ]; then
            generated_image="${SDK_BUILD_DIR}/${generated_image_name}"
            break
        fi
    done

    if [ -z "$generated_image" ]; then
        echo "Error: No generated image file found!"
        return 1
    fi

    # Get just the filename without path
    generated_image_name=$(basename "$generated_image")

    # Get the file extension
    extension="${generated_image_name##*.}"

    # Rename the file
    mv "$generated_image" "${SDK_BUILD_DIR}/${image}.${extension}" || return 1

    echo "Compress image ${image}.${extension}.gz, it will take a while"

    gzip -k -f "${SDK_BUILD_DIR}/${image}.${extension}" || return 1
    chmod a+rw "${SDK_BUILD_DIR}/${image}.${extension}" "${SDK_BUILD_DIR}/${image}.${extension}.gz" || return 1
    md5sum "${SDK_BUILD_DIR}/${image}.${extension}" "${SDK_BUILD_DIR}/${image}.${extension}.gz" > "${SDK_BUILD_DIR}/${image}.${extension}.gz.md5" || return 1

    echo "Generated image done, at ${SDK_BUILD_DIR}/${image}.${extension}"

    if [ "$generated_image_name" = "sysimage-sdcard.img" ] && \
       [ -f "${SDK_BUILD_DIR}/sysimage-sdcard.kdimg" ]; then
        mv "${SDK_BUILD_DIR}/sysimage-sdcard.kdimg" "${SDK_BUILD_DIR}/${image}.kdimg" || return 1
        echo "Compress image ${image}.kdimg.gz, it will take a while"
        gzip -k -f "${SDK_BUILD_DIR}/${image}.kdimg" || return 1
        chmod a+rw "${SDK_BUILD_DIR}/${image}.kdimg" "${SDK_BUILD_DIR}/${image}.kdimg.gz" || return 1
        md5sum "${SDK_BUILD_DIR}/${image}.kdimg" "${SDK_BUILD_DIR}/${image}.kdimg.gz" > "${SDK_BUILD_DIR}/${image}.kdimg.gz.md5" || return 1
        echo "Generated MMC kdimage done, at ${SDK_BUILD_DIR}/${image}.kdimg"
    fi

    if [ "$generated_image_name" = "sysimage-spinor.kdimg" ] && \
       [ -f "${SDK_BUILD_DIR}/sysimage-spinor.bin" ]; then
        mv "${SDK_BUILD_DIR}/sysimage-spinor.bin" "${SDK_BUILD_DIR}/${image}.bin" || return 1
        gzip -k -f "${SDK_BUILD_DIR}/${image}.bin" || return 1
        chmod a+rw "${SDK_BUILD_DIR}/${image}.bin" "${SDK_BUILD_DIR}/${image}.bin.gz" || return 1
        (cd "${SDK_BUILD_DIR}" && sha256sum "${image}.bin" > "${image}.bin.sha256") || return 1
        echo "Generated SPI NOR factory image, program at offset 0: ${SDK_BUILD_DIR}/${image}.bin"
    fi
}

gen_ota_image()
{
    local config="$1";
    local image="$2";
    local generated_image;
    local generated_image_name;

    # 如果没有对应的 kdimage 配置文件，则直接返回
    if [ ! -f "${config}" ]; then
        return
    fi

    echo "Generate kdimage by config ${config}"

    # 清理上一次生成的 *.kdimg，避免被 find 误选
    rm -f "${SDK_BUILD_DIR}"/*.kdimg 2>/dev/null || true

    if ! python3 "${SDK_TOOLS_DIR}/genimage.py" --rootpath "${SDK_BUILD_IMAGES_DIR}" --outputpath "${SDK_BUILD_DIR}" --config "${config}"; then
        echo "Error: Kdimage generation failed for config ${config}!"
        return 1
    fi

    # 只寻找 kdimg（文件名由 cfg 中的 image 名决定，这里不依赖固定前缀）
    generated_image=$(find "${SDK_BUILD_DIR}" -maxdepth 1 -type f -name "*.kdimg" | head -n 1)

    if [ -z "$generated_image" ]; then
        echo "Error: No kdimg image file found for config ${config}!"
        return 1
    fi

    generated_image_name=$(basename "$generated_image")

    #cp $generated_image ${SDK_BUILD_IMAGES_DIR}/sdcard/
    mv "$generated_image" "${SDK_BUILD_DIR}/${image}.kdimg" || return 1

    echo "Compress kdimage ${image}.kdimg.gz, it will take a while"

    gzip -k -f "${SDK_BUILD_DIR}/${image}.kdimg" || return 1
    chmod a+rw "${SDK_BUILD_DIR}/${image}.kdimg" "${SDK_BUILD_DIR}/${image}.kdimg.gz" || return 1
    md5sum "${SDK_BUILD_DIR}/${image}.kdimg" "${SDK_BUILD_DIR}/${image}.kdimg.gz" > "${SDK_BUILD_DIR}/${image}.kdimg.gz.md5" || return 1

    echo "Generated kdimage done, at ${SDK_BUILD_DIR}/${image}.kdimg"
}

parse_repo_version()
{
    local repo_dir="$1"
    local revision
    local latest_tag
    local commitid

    pushd "$repo_dir" > /dev/null || return 1
    git fetch --tags > /dev/null 2>&1 || true

    if git describe --tags --exact-match > /dev/null 2>&1; then
        revision=$(git describe --long --tags --dirty --always)
    else
        commitid=$(git rev-parse --short HEAD)
        latest_tag=$(git tag --sort=-v:refname | head -n 1)

        if [ -n "$latest_tag" ]; then
            commit_count=$(git rev-list --count "${latest_tag}..HEAD" 2>/dev/null || echo "0")

            revision="${latest_tag}-${commit_count}-g${commitid}"
        else
            revision="${commitid}"
        fi
    fi
    popd > /dev/null || return 1

    echo "$revision"
}

parse_nncase_version()
{
    # Extract the version from the header file
    VERSION=$(grep -oP '(?<=#define NNCASE_VERSION ")[^"]*' ${SDK_RTSMART_SRC_DIR}/libs/nncase/riscv64/nncase/include/nncase/version.h)

    echo "$VERSION"
}

# generate nncase version
nncase_version=$(parse_nncase_version)

repo_info_file=${SDK_BUILD_DIR}/repo_info
gen_repo_info
cp -f $repo_info_file ${SDK_BUILD_IMAGES_DIR}/sdcard/revision.txt

# Read the file line by line
while IFS='=' read -r key value; do
  # Skip empty lines or lines that don't contain '='
  if [ -z "$key" ] || [ -z "$value" ]; then
    continue
  fi

  # Assign the value to the variable
  eval "$key=\"$value\""

  # Print the variable to verify
  echo "Repo '$key' commit is '${!key}'"
done < "$repo_info_file"

# Delete kmodels if running in CI
if [ "$IS_CI" = "2" ]; then
    mkdir -p ${SDK_BUILD_IMAGES_DIR}/sdcard/examples/kmodel/
    rm -rf ${SDK_BUILD_IMAGES_DIR}/sdcard/examples/kmodel/*

    output_file="${SDK_BUILD_IMAGES_DIR}/sdcard/README.txt"
    cat <<EOF > "$output_file"
请从网络下载模型文件并解压，将“ai_poc/kmodel”下的模型文件复制到SDCARD分区的“examples/kmodel”目录
Please download the model file from the Internet and decompress it. Copy the model file under "ai_poc/kmodel" to the "examples/kmodel" directory of the SDCARD partition.
下载地址为https://download.kendryte.com/k230/downloads/kmodel/kmodel_v$nncase_version.tgz
EOF
fi

# generate image name
if [ "$IS_CI" = "1" ] || [ "$IS_CI" = "2" ]; then
    if [ "$CONFIG_SDK_ENABLE_CANMV" = "y" ]; then
        canmv_revision=$(parse_repo_version ${SDK_CANMV_SRC_DIR})
        image_name="${MK_IMAGE_NAME}_micropython_PreRelease_nncase_v${nncase_version}"
    else
        rtsmart_revision=$(parse_repo_version ${SDK_RTSMART_SRC_DIR})
        image_name="${MK_IMAGE_NAME}_rtsmart_PreRelease_nncase_v${nncase_version}"
    fi
else
    if [ "$CONFIG_SDK_ENABLE_CANMV" = "y" ]; then
        if [ -z "$CI" ]; then
            canmv_revision="local"
        else
            canmv_revision=$(parse_repo_version ${SDK_CANMV_SRC_DIR})
        fi
        echo "canmv_revision '${canmv_revision}'"
        image_name="${MK_IMAGE_NAME}_micropython_${canmv_revision}_nncase_v${nncase_version}"
    else
        if [ -z "$CI" ]; then
            rtsmart_revision="local"
        else
            rtsmart_revision=$(parse_repo_version ${SDK_RTSMART_SRC_DIR})
        fi
        image_name="${MK_IMAGE_NAME}_rtsmart_${rtsmart_revision}_nncase_v${nncase_version}"
    fi
fi

gen_ota_image "${SDK_BOARD_DIR}/genimage-sdcard-ota.cfg" "${image_name}_ota" || exit 1
# Image file genimage installs into the first matching partition of the board layout
genimage_part_image() {
    awk -v parts="$2" '
        BEGIN { n = split(parts, want, " ") }
        $1 == "partition" { cur = $2; sub(/\{.*/, "", cur); hit = 0; for (i = 1; i <= n; i++) if (cur == want[i]) hit = 1 }
        hit && /image[ \t]*=/ { v = $0; sub(/.*image[ \t]*=[ \t]*"/, "", v); sub(/".*/, "", v); print v; exit }
    ' "$1"
}

sdk_path() {
    case "$1" in
        /*) echo "$1" ;;
        *) echo "${SDK_SRC_ROOT_DIR}/$1" ;;
    esac
}

if [ "${CONFIG_ENABLE_OTA}" = "y" ] && [ -f "${SDK_TOOLS_DIR}/gen_ota_pkg.py" ] && [ -f "${SDK_BUILD_IMAGES_DIR}/opensbi/opensbi_rtt_system.bin" ]; then
    ota_chip="k230"
    if [ "${CONFIG_BOARD_CHIP_K230D}" = "y" ]; then
        ota_chip="k230d"
    fi

    # fw_ver_str holds 31 bytes: revision plus nncase version when it fits
    ota_rev="${canmv_revision:-${rtsmart_revision:-local}}"
    ota_ver_str="${ota_rev}_nncase${nncase_version}"
    if [ "$(printf '%s' "${ota_ver_str}" | wc -c)" -gt 31 ]; then
        ota_ver_str=$(python3 -c 'import sys; print(sys.argv[1].encode("utf-8")[:31].decode("utf-8", "ignore"), end="")' "${ota_rev}")
        echo "OTA: version string shortened to '${ota_ver_str}'"
    fi
    # Monotonic build version (UTC YYMMDDHHMM); SOURCE_DATE_EPOCH keeps rebuilds reproducible.
    # YYMMDDHHMM fits the 32-bit field only for 2000..2042, so the time is clamped to that range
    # (a pre-2000 SOURCE_DATE_EPOCH such as 0 would otherwise overflow, and so would 2043+).
    if [ -n "${OTA_FW_VERSION}" ]; then
        ota_fw_version="${OTA_FW_VERSION}"
    else
        ota_epoch="${SOURCE_DATE_EPOCH:-$(date +%s)}"
        if ! [[ "${ota_epoch}" =~ ^[0-9]+$ ]]; then
            echo "OTA: SOURCE_DATE_EPOCH '${ota_epoch}' is not a number of seconds" >&2
            exit 1
        fi
        if [ "${ota_epoch}" -lt 946684800 ]; then          # 2000-01-01 00:00:00 UTC
            echo "OTA: build time is before 2000; fw_version clamped to 2000-01-01 00:00"
            ota_epoch=946684800
        elif [ "${ota_epoch}" -gt 2303683199 ]; then       # 2042-12-31 23:59:59 UTC
            echo "OTA: build time is after 2042; fw_version clamped to 2042-12-31 23:59 (set OTA_FW_VERSION to override)"
            ota_epoch=2303683199
        fi
        ota_fw_version=$(date -u -d "@${ota_epoch}" +%y%m%d%H%M | sed 's/^0*//')
    fi

    ota_pkg_args=(
        --output "${SDK_BUILD_DIR}/${image_name}_ota.kota"
        --chip "${ota_chip}"
        --board "${CONFIG_BOARD}"
        --fw-ver-str "${ota_ver_str}"
        --fw-version "${ota_fw_version}"
        --rollback-index "${CONFIG_OTA_PKG_ROLLBACK_INDEX:-0}"
        --rtt "${SDK_BUILD_IMAGES_DIR}/opensbi/opensbi_rtt_system.bin"
    )
    if [ -f "${SDK_BUILD_IMAGES_DIR}/rtapp/rtapp.elf.gz" ]; then
        ota_pkg_args+=(--rtapp "${SDK_BUILD_IMAGES_DIR}/rtapp/rtapp.elf.gz")
    fi
    if [ "${CONFIG_OTA_PKG_INCLUDE_SPL}" = "y" ]; then
        # Package exactly the SPL file this board's layout installs (SPI media use the word-swapped one)
        ota_spl_image=$(genimage_part_image "${SDK_BOARD_DIR}/${CONFIG_BOARD_GEN_IMAGE_CFG_FILE}" "spl spl_a")
        if [ -z "${ota_spl_image}" ] || [ ! -f "${SDK_BUILD_IMAGES_DIR}/${ota_spl_image}" ]; then
            echo "OTA: CONFIG_OTA_PKG_INCLUDE_SPL=y but no SPL image found for ${CONFIG_BOARD_GEN_IMAGE_CFG_FILE}" >&2
            exit 1
        fi
        ota_pkg_args+=(--spl "${SDK_BUILD_IMAGES_DIR}/${ota_spl_image}")
    fi
    if [ -n "${CONFIG_OTA_PKG_SIGN_KEY}" ]; then
        ota_key_path=$(realpath -m "$(sdk_path "${CONFIG_OTA_PKG_SIGN_KEY}")")
        case "${ota_key_path}" in
            "$(realpath -m "${SDK_SRC_ROOT_DIR}")"/*)
                echo "OTA: WARNING: private signing key is inside the SDK worktree: ${ota_key_path}" >&2 ;;
        esac
        ota_sign_algo="ecdsa-p256"
        if [ "${CONFIG_OTA_PUBKEY_ALGO_RSA2048_PSS}" = "y" ]; then
            ota_sign_algo="rsa2048-pss"
        elif [ "${CONFIG_OTA_PUBKEY_ALGO_SM2}" = "y" ]; then
            ota_sign_algo="sm2"
        fi
        ota_pkg_args+=(--sign-algo "${ota_sign_algo}" --key "${ota_key_path}")
    fi
    python3 "${SDK_TOOLS_DIR}/gen_ota_pkg.py" "${ota_pkg_args[@]}" || exit 1
fi
gen_image "${SDK_BOARD_DIR}/${CONFIG_BOARD_GEN_IMAGE_CFG_FILE}" "$image_name" || exit 1
