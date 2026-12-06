#!/usr/bin/env bash
# 公网 IP 变了以后，把 Caddy 的域名改成新 IP 对应的 sslip.io 名字，并重新加载（Caddy 会自己申请新证书，约十几秒）。
#
# 为什么需要：sslip.io 的域名是用 IP 拼出来的（47.76.25.88 → 47-76-25-88.sslip.io）。阿里云 ECS「停机再启动」后，如果没有绑定弹性公网 IP（EIP），
# 公网 IP 会换一个，Caddyfile 里的旧域名就指向别人的机器 / 没人的地址：网站打不开，已经装成 App 的手机会一直显示旧的缓存页面。
# 想让地址永远不变：在阿里云控制台给这台机器绑一个弹性公网 IP（EIP），或者用自己的域名。
#
# 用法（在服务器上，root 或 sudo）：  sudo bash deploy/update-sslip-domain.sh
set -euo pipefail

CADDYFILE=/etc/caddy/Caddyfile
IP=$(curl -s -m 8 http://100.100.100.200/latest/meta-data/eipv4 || true)               # 阿里云元数据：绑了 EIP 就有这个
case "$IP" in *.*.*.*) ;; *) IP=$(curl -s -m 8 http://100.100.100.200/latest/meta-data/public-ipv4 || true) ;; esac
case "$IP" in *.*.*.*) ;; *) IP=$(curl -s -m 8 https://ifconfig.me || true) ;; esac
if ! echo "$IP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then echo "取不到本机公网 IP（得到：$IP），没有改任何东西。"; exit 1; fi

NAME="${IP//./-}.sslip.io"
if grep -q "^$NAME " "$CADDYFILE" || grep -q "^$NAME{" "$CADDYFILE"; then echo "Caddyfile 里已经是 $NAME，不用改。"; exit 0; fi

cp "$CADDYFILE" "$CADDYFILE.bak-$(date +%Y%m%d%H%M%S)"
sed -i -E "s/^[0-9]+-[0-9]+-[0-9]+-[0-9]+\.sslip\.io/$NAME/" "$CADDYFILE"
caddy validate --config "$CADDYFILE"
systemctl reload caddy
echo "已改成 https://$NAME ，证书申请中（十几秒）。手机上的 App 要用新地址重新打开（旧地址已经不是这台机器了）。"
