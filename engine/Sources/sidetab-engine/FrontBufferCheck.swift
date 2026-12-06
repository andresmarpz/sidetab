import Foundation

/// Headless check for the host side of front-buffer present (spec 02 §2, §6): the setting defaults
/// off, `--front-buffer` forces it on, `configure` parses it, and CONFIG only asks for it when the
/// tablet offered it. Exits non-zero with the failing step.
enum FrontBufferCheck {
    static func run() -> Int32 {
        if Settings().frontBuffer {
            print("FRONT BUFFER FAIL: the default is not off")
            return 1
        }

        guard case .configure(_, _, _, _, _, _, _, _, _, let configured, _)? =
            Command.parse(#"{"cmd":"configure","frontBuffer":true}"#) else {
            print("FRONT BUFFER FAIL: configure.frontBuffer does not parse")
            return 1
        }
        guard configured == true else {
            print("FRONT BUFFER FAIL: configure.frontBuffer parsed as \(String(describing: configured))")
            return 1
        }
        guard case .configure(_, _, _, _, _, _, _, _, _, let missing, _)? = Command.parse(#"{"cmd":"configure"}"#),
              missing == nil else {
            print("FRONT BUFFER FAIL: a configure without frontBuffer did not stay nil")
            return 1
        }

        if !parseOptions(["sidetab-engine", "--front-buffer"]).settings.frontBuffer {
            print("FRONT BUFFER FAIL: --front-buffer did not turn it on")
            return 1
        }
        if parseOptions(["sidetab-engine"]).settings.frontBuffer {
            print("FRONT BUFFER FAIL: the setting is on without the flag")
            return 1
        }
        if !parseOptions(["sidetab-engine", "--front-buffer"]).forceFront {
            print("FRONT BUFFER FAIL: --front-buffer does not force the setting against configure")
            return 1
        }

        var hello = Hello.parse(Data(#"""
        {"protocol":3,"device":"t","widthPx":2400,"heightPx":1600,"stills":["png"],"present":["front"]}
        """#.utf8))
        if hello?.present != ["front"] {
            print("FRONT BUFFER FAIL: HELLO present did not parse")
            return 1
        }
        hello = Hello.parse(Data(#"""
        {"protocol":3,"device":"t","widthPx":2400,"heightPx":1600,"stills":["png"]}
        """#.utf8))
        if hello?.present.isEmpty != true {
            print("FRONT BUFFER FAIL: a HELLO without present is not empty")
            return 1
        }

        print("FRONT BUFFER OK")
        return 0
    }
}
