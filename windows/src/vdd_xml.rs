/// Updates Virtual Display Driver's `vdd_settings.xml` while preserving all existing settings.
///
/// Format relied on from VirtualDrivers/Virtual-Display-Driver
/// `Virtual Display Driver (HDR)/MttVDD/Driver.cpp` (commit dc71c439285e, release 26.12.3):
/// - `loadSettings()` reads `<monitors><count>`, `<global><g_refresh_rate>`, and
///   `<resolutions><resolution><width>W</width><height>H</height><refresh_rate>R</refresh_rate></resolution>`.
/// - `loadSettings()` clamps `<count>0</count>` to 1, so we ensure `<count>` is at least 1.
pub fn ensure_vdd_resolutions(
    existing_xml: Option<&str>,
    resolutions: &[(u32, u32, u32)],
) -> (String, bool) {
    let base = match existing_xml {
        Some(xml) if xml.contains("<vdd_settings>") => xml.to_string(),
        _ => default_vdd_xml(resolutions),
    };
    if existing_xml.is_none() || !existing_xml.unwrap_or("").contains("<vdd_settings>") {
        return (base, true);
    }

    let mut xml = base;
    let mut changed = false;

    // Ensure <count> is >= 1.
    if let (Some(start), Some(end)) = (xml.find("<count>"), xml.find("</count>")) {
        let val_start = start + "<count>".len();
        if val_start <= end {
            let current = xml[val_start..end].trim().parse::<u32>().unwrap_or(0);
            if current == 0 {
                xml.replace_range(val_start..end, "1");
                changed = true;
            }
        }
    }

    let existing_pairs = parse_existing_resolutions(&xml);
    let global_rates = parse_tag_u32s(&xml, "g_refresh_rate");

    let mut additions = String::new();
    for &(w, h, fps) in resolutions {
        let has_exact = existing_pairs.iter().any(|&(ew, eh, ef)| {
            ew == w && eh == h && (ef == fps || global_rates.contains(&fps))
        });
        if !has_exact {
            additions.push_str(&format!(
                "        <resolution>\n            <width>{}</width>\n            <height>{}</height>\n            <refresh_rate>{}</refresh_rate>\n        </resolution>\n",
                w, h, fps
            ));
        }
    }

    if !additions.is_empty() {
        if let Some(pos) = xml.find("</resolutions>") {
            xml.insert_str(pos, &additions);
            changed = true;
        } else if let Some(pos) = xml.find("</vdd_settings>") {
            let block = format!("    <resolutions>\n{}    </resolutions>\n", additions);
            xml.insert_str(pos, &block);
            changed = true;
        }
    }

    (xml, changed)
}

fn parse_tag_u32s(xml: &str, tag: &str) -> Vec<u32> {
    let open = format!("<{}>", tag);
    let close = format!("</{}>", tag);
    let mut out = Vec::new();
    let mut rest = xml;
    while let Some(s) = rest.find(&open) {
        rest = &rest[s + open.len()..];
        let Some(e) = rest.find(&close) else {
            break;
        };
        if let Ok(val) = rest[..e].trim().parse::<f64>() {
            out.push(val.round() as u32);
        }
        rest = &rest[e + close.len()..];
    }
    out
}

fn parse_existing_resolutions(xml: &str) -> Vec<(u32, u32, u32)> {
    let mut out = Vec::new();
    let mut rest = xml;
    while let Some(s) = rest.find("<resolution>") {
        rest = &rest[s + "<resolution>".len()..];
        let Some(e) = rest.find("</resolution>") else {
            break;
        };
        let block = &rest[..e];
        let w = parse_tag_u32s(block, "width").into_iter().next();
        let h = parse_tag_u32s(block, "height").into_iter().next();
        let rates = parse_tag_u32s(block, "refresh_rate");
        if let (Some(w), Some(h)) = (w, h) {
            if rates.is_empty() {
                out.push((w, h, 60));
            } else {
                for r in rates {
                    out.push((w, h, r));
                }
            }
        }
        rest = &rest[e + "</resolution>".len()..];
    }
    out
}

fn default_vdd_xml(resolutions: &[(u32, u32, u32)]) -> String {
    let mut res_block = String::new();
    for &(w, h, fps) in resolutions {
        res_block.push_str(&format!(
            "        <resolution>\n            <width>{}</width>\n            <height>{}</height>\n            <refresh_rate>{}</refresh_rate>\n        </resolution>\n",
            w, h, fps
        ));
    }
    format!(
        "<?xml version='1.0' encoding='utf-8'?>\n<vdd_settings>\n    <monitors>\n        <count>1</count>\n    </monitors>\n    <gpu>\n        <friendlyname>default</friendlyname>\n    </gpu>\n    <global>\n        <g_refresh_rate>60</g_refresh_rate>\n        <g_refresh_rate>120</g_refresh_rate>\n    </global>\n    <resolutions>\n{}    </resolutions>\n    <logging>\n        <SendLogsThroughPipe>false</SendLogsThroughPipe>\n        <logging>false</logging>\n        <debuglogging>false</debuglogging>\n    </logging>\n    <colour>\n        <SDR10bit>false</SDR10bit>\n        <HDRPlus>false</HDRPlus>\n        <ColourFormat>RGB</ColourFormat>\n    </colour>\n    <cursor>\n        <HardwareCursor>true</HardwareCursor>\n        <CursorMaxX>128</CursorMaxX>\n        <CursorMaxY>128</CursorMaxY>\n        <AlphaCursorSupport>true</AlphaCursorSupport>\n        <XorCursorSupportLevel>2</XorCursorSupportLevel>\n    </cursor>\n</vdd_settings>\n",
        res_block
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn appends_missing_tablet_resolution_preserving_existing_xml() {
        let sample = r#"<?xml version='1.0' encoding='utf-8'?>
<vdd_settings>
    <monitors>
        <count>1</count>
    </monitors>
    <gpu>
        <friendlyname>NVIDIA GeForce RTX 4090</friendlyname>
    </gpu>
    <global>
        <g_refresh_rate>60</g_refresh_rate>
    </global>
    <resolutions>
        <resolution>
            <width>1920</width>
            <height>1080</height>
            <refresh_rate>60</refresh_rate>
        </resolution>
    </resolutions>
</vdd_settings>
"#;
        let (updated, changed) = ensure_vdd_resolutions(Some(sample), &[(2400, 1600, 60)]);
        assert!(changed);
        assert!(updated.contains("NVIDIA GeForce RTX 4090"));
        assert!(updated.contains("<width>2400</width>"));
        assert!(updated.contains("<height>1600</height>"));

        // Second pass must be a no-op.
        let (_, changed_again) = ensure_vdd_resolutions(Some(&updated), &[(2400, 1600, 60)]);
        assert!(!changed_again);
    }

    #[test]
    fn creates_default_xml_when_missing() {
        let (xml, changed) = ensure_vdd_resolutions(None, &[(2400, 1600, 60), (2400, 1600, 120)]);
        assert!(changed);
        assert!(xml.contains("<count>1</count>"));
        assert!(xml.contains("<width>2400</width>"));
        assert!(xml.contains("<refresh_rate>120</refresh_rate>"));
    }
}
