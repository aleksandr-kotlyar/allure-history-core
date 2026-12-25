FROM python:3.14.5-alpine

RUN apk update \
    && apk upgrade \
    && apk --no-cache add git openjdk17-jre

ARG ALLURE_VERSION=2.46.2
RUN wget -q -O /tmp/allure-commandline.tgz \
    "https://repo.maven.apache.org/maven2/io/qameta/allure/allure-commandline/${ALLURE_VERSION}/allure-commandline-${ALLURE_VERSION}.tgz" \
    && tar -zxf /tmp/allure-commandline.tgz -C / \
    && rm /tmp/allure-commandline.tgz

ARG S5CMD_VERSION=2.4.2
ARG TARGETARCH
RUN case "${TARGETARCH:-$(uname -m)}" in \
        amd64|x86_64) \
            S5CMD_ARCH=64bit; \
            S5CMD_SHA256=9c5108bd1f6466f4d97d59c9ae44248d7b0d8605b7b80e10d34f52eb6cae67c4 \
            ;; \
        arm64|aarch64) \
            S5CMD_ARCH=arm64; \
            S5CMD_SHA256=56f4dde81ae5031fe69db3f41eb612ec48e5cd97ef89cc95e572eb098fb7175b \
            ;; \
        *) \
            echo "Unsupported s5cmd architecture: ${TARGETARCH:-$(uname -m)}" >&2; \
            exit 1 \
            ;; \
    esac \
    && S5CMD_ARCHIVE="s5cmd_${S5CMD_VERSION}_Linux-${S5CMD_ARCH}.tar.gz" \
    && wget -q -O "/tmp/${S5CMD_ARCHIVE}" \
        "https://github.com/terryrankine/s5cmd/releases/download/v${S5CMD_VERSION}/${S5CMD_ARCHIVE}" \
    && echo "${S5CMD_SHA256}  /tmp/${S5CMD_ARCHIVE}" | sha256sum -c - \
    && mkdir -p /usr/share/licenses/s5cmd \
    && tar -zxf "/tmp/${S5CMD_ARCHIVE}" -C /usr/local/bin s5cmd \
    && tar -zxf "/tmp/${S5CMD_ARCHIVE}" -C /usr/share/licenses/s5cmd LICENSE \
    && chmod +x /usr/local/bin/s5cmd \
    && rm "/tmp/${S5CMD_ARCHIVE}" \
    && s5cmd version

ENV PATH="/allure-${ALLURE_VERSION}/bin:${PATH}"
ENV ALLURE_HISTORY_CORE_DIR="/opt/allure-history-core"

COPY LICENSE /usr/share/licenses/allure-history-core/LICENSE

WORKDIR /opt/allure-history-core
COPY requirements-runtime.txt ./
RUN pip install --no-cache-dir -r requirements-runtime.txt
COPY allure_cli.py allure_history.py ci_adapter.py generate_index.py github_adapter.py gitlab_adapter.py s3_adapter.py s3_cleanup.py s3_transfer.py s3_tree.py prune_reports.py pages_publish.py report_paths.py smoke_public_pages.py ./
COPY --chmod=755 bin/allure-history* /usr/local/bin/

WORKDIR /work
