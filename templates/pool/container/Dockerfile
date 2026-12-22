ARG BASE_IMAGE=ubuntu:24.04
ARG APT_MIRROR=mirrors.ustc.edu.cn
FROM ${BASE_IMAGE}
ARG APT_MIRROR

COPY packages.txt /tmp/packages.txt

RUN set -eux; \
    echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf; \
    if [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then \
      sed -i -E "s#http://(archive|security)\.ubuntu\.com/ubuntu#http://${APT_MIRROR}/ubuntu#g; s#http://ports\.ubuntu\.com/ubuntu-ports#http://${APT_MIRROR}/ubuntu-ports#g" /etc/apt/sources.list.d/ubuntu.sources; \
    fi; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get install -y -q --no-install-recommends $(grep -v '^#' /tmp/packages.txt | tr '\n' ' '); \
    rm -f /tmp/packages.txt; \
    userdel -r ubuntu 2>/dev/null || true; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    mkdir -p /opt/tools /opt/cf-ssh; \
    echo 'export PATH=/opt/tools/bin:$PATH' > /etc/profile.d/pool-tools.sh

ENV PATH=/opt/tools/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

CMD ["sleep", "infinity"]
