use std::collections::HashSet;
use std::fmt::Write as _;
use std::net::{IpAddr, Ipv4Addr};
use std::time::{Duration, Instant};

use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine as _;

pub const QR_TTL: Duration = Duration::from_secs(120);
pub const QR_MAX_FAILED_ATTEMPTS: u32 = 5;
pub const QR_MAX_ADDRESSES: usize = 4;
pub const QR_MAX_NAME_BYTES: usize = 48;

const VIRTUAL_IFACE_KEYWORDS: [&str; 10] = [
    "vethernet",
    "wsl",
    "docker",
    "vmware",
    "virtualbox",
    "hyper-v",
    "npcap",
    "tailscale",
    "wireguard",
    "utun",
];

pub struct ActiveQrToken {
    pub token: [u8; 16],
    pub expires_at: Instant,
    pub failed_attempts: u32,
}

/// IPv4 LAN addresses in pairing priority order. Windows listens on IPv4 only, so IPv6 is never used.
pub fn lan_addresses(include_loopback: bool) -> Vec<String> {
    let entries: Vec<(String, IpAddr)> = match if_addrs::get_if_addrs() {
        Ok(list) => list
            .into_iter()
            .map(|iface| (iface.name, iface.addr.ip()))
            .collect(),
        Err(_) => Vec::new(),
    };
    filter_and_sort_addresses(&entries, include_loopback)
}

pub fn filter_and_sort_addresses(
    entries: &[(String, IpAddr)],
    include_loopback: bool,
) -> Vec<String> {
    let mut scored: Vec<(u8, String)> = Vec::new();
    for (name, ip) in entries {
        let IpAddr::V4(v4) = ip else {
            continue;
        };
        if v4.is_loopback() || v4.is_unspecified() || v4.is_multicast() || v4.is_link_local() {
            continue;
        }
        let tier = if v4.is_private() {
            if interface_is_virtual(name) {
                1
            } else {
                0
            }
        } else {
            2
        };
        scored.push((tier, v4.to_string()));
    }
    scored.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));

    let mut seen = HashSet::new();
    let mut out: Vec<String> = Vec::new();
    for (_, addr) in scored {
        if out.len() >= QR_MAX_ADDRESSES {
            break;
        }
        if seen.insert(addr.clone()) {
            out.push(addr);
        }
    }

    if include_loopback && out.len() < QR_MAX_ADDRESSES && !seen.contains("127.0.0.1") {
        out.push(Ipv4Addr::LOCALHOST.to_string());
    }
    out
}

fn interface_is_virtual(name: &str) -> bool {
    let lower = name.to_ascii_lowercase();
    VIRTUAL_IFACE_KEYWORDS
        .iter()
        .any(|keyword| lower.contains(keyword))
}

pub fn percent_encode_unreserved(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    for byte in input.as_bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                out.push(*byte as char)
            }
            _ => {
                let _ = write!(out, "%{:02X}", byte);
            }
        }
    }
    out
}

pub fn truncate_utf8(input: &str, max_bytes: usize) -> &str {
    if input.len() <= max_bytes {
        return input;
    }
    let mut end = 0;
    for (index, ch) in input.char_indices() {
        let next = index + ch.len_utf8();
        if next > max_bytes {
            break;
        }
        end = next;
    }
    &input[..end]
}

pub fn build_pair_uri(
    host_id: &str,
    host_name: &str,
    addresses: &[String],
    port: u16,
    token: &[u8; 16],
) -> String {
    let name = percent_encode_unreserved(truncate_utf8(host_name.trim(), QR_MAX_NAME_BYTES));
    let mut uri = format!("sidetab://pair?v=1&id={}", host_id);
    if !name.is_empty() {
        uri.push_str("&n=");
        uri.push_str(&name);
    }
    uri.push_str("&a=");
    uri.push_str(&addresses.join(","));
    let _ = write!(uri, "&p={}&t={}", port, URL_SAFE_NO_PAD.encode(token));
    uri
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(name: &str, addr: &str) -> (String, IpAddr) {
        (name.to_string(), addr.parse().unwrap())
    }

    #[test]
    fn filters_and_orders_ipv4_addresses() {
        let entries = vec![
            entry("docker0", "172.17.0.1"),
            entry("Ethernet", "192.168.1.42"),
            entry("Wi-Fi", "10.0.0.5"),
            entry("Tailscale", "100.101.102.103"),
            entry("lo0", "127.0.0.1"),
            entry("Ethernet", "169.254.10.10"),
            entry("Ethernet", "224.0.0.251"),
            entry("Ethernet", "0.0.0.0"),
            entry("Ethernet", "fd12:3456::1"),
            entry("vEthernet (WSL)", "192.168.56.1"),
        ];
        let addresses = filter_and_sort_addresses(&entries, false);
        assert_eq!(
            addresses,
            vec!["10.0.0.5", "192.168.1.42", "172.17.0.1", "192.168.56.1"]
        );
    }

    #[test]
    fn caps_at_four_and_skips_ipv6_and_mapped_addresses() {
        let entries = vec![
            entry("e1", "192.168.1.1"),
            entry("e2", "192.168.1.2"),
            entry("e3", "192.168.1.3"),
            entry("e4", "192.168.1.4"),
            entry("e5", "192.168.1.5"),
            entry("e6", "::ffff:127.0.0.1"),
            entry("e7", "2001:db8::1"),
        ];
        assert_eq!(
            filter_and_sort_addresses(&entries, false),
            vec!["192.168.1.1", "192.168.1.2", "192.168.1.3", "192.168.1.4"]
        );
    }

    #[test]
    fn loopback_is_appended_only_when_asked() {
        let entries = vec![entry("Ethernet", "192.168.1.42")];
        assert_eq!(
            filter_and_sort_addresses(&entries, true),
            vec!["192.168.1.42", "127.0.0.1"]
        );
        assert_eq!(
            filter_and_sort_addresses(&entries, false),
            vec!["192.168.1.42"]
        );
        assert_eq!(
            filter_and_sort_addresses(&[], true),
            vec!["127.0.0.1"]
        );
        assert!(filter_and_sort_addresses(&[], false).is_empty());
    }

    #[test]
    fn percent_encoding_keeps_the_unreserved_set_only() {
        assert_eq!(
            percent_encode_unreserved("Ada's MacBook Pro"),
            "Ada%27s%20MacBook%20Pro"
        );
        assert_eq!(percent_encode_unreserved("a-b_c.d~e"), "a-b_c.d~e");
        assert_eq!(percent_encode_unreserved("a&b=c"), "a%26b%3Dc");
        assert_eq!(percent_encode_unreserved("é"), "%C3%A9");
    }

    #[test]
    fn truncates_utf8_on_character_boundaries() {
        assert_eq!(truncate_utf8("abcdef", 4), "abcd");
        assert_eq!(truncate_utf8("aé", 3), "aé");
        assert_eq!(truncate_utf8("aé", 2), "a");
        assert_eq!(truncate_utf8("abc", 10), "abc");
        let long = "é".repeat(30);
        let cut = truncate_utf8(&long, 48);
        assert_eq!(cut.len(), 48);
        assert!(cut.chars().all(|c| c == 'é'));
    }

    #[test]
    fn builds_the_vector_uri() {
        let token = hex16("404142434445464748494a4b4c4d4e4f");
        let uri = build_pair_uri(
            "727235892575dc68a1db851287f453e5",
            "Ada's MacBook Pro",
            &["192.168.1.42".to_string(), "fd12:3456::1".to_string()],
            7878,
            &token,
        );
        assert_eq!(
            uri,
            "sidetab://pair?v=1&id=727235892575dc68a1db851287f453e5&n=Ada%27s%20MacBook%20Pro&a=192.168.1.42,fd12:3456::1&p=7878&t=QEFCQ0RFRkdISUpLTE1OTw"
        );
    }

    #[test]
    fn omits_an_empty_name() {
        let uri = build_pair_uri("id", "   ", &["192.168.1.42".to_string()], 7878, &[0u8; 16]);
        assert_eq!(
            uri,
            "sidetab://pair?v=1&id=id&a=192.168.1.42&p=7878&t=AAAAAAAAAAAAAAAAAAAAAA"
        );
    }

    fn hex16(hex: &str) -> [u8; 16] {
        let mut out = [0u8; 16];
        for (i, byte) in out.iter_mut().enumerate() {
            *byte = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16).unwrap();
        }
        out
    }
}
