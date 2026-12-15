import Foundation

public enum QuotaParsers {
    // MARK: - Claude statusline JSON

    public struct ClaudeLimits: Equatable, Sendable {
        public var fiveHour: QuotaWindow?
        public var sevenDay: QuotaWindow?
        public var extraLabel: String?
        public var extraQuota: ModelQuotaLabel?

        public init(
            fiveHour: QuotaWindow? = nil,
            sevenDay: QuotaWindow? = nil,
            extraLabel: String? = nil,
            extraQuota: ModelQuotaLabel? = nil
        ) {
            self.fiveHour = fiveHour
            self.sevenDay = sevenDay
            self.extraLabel = extraLabel ?? extraQuota?.formatted(for: .used)
            self.extraQuota = extraQuota
        }

        public var windows: [QuotaWindow] {
            [fiveHour, sevenDay].compactMap { $0 }
        }

        /// Takes each missing reset time from `other` (the status line's epoch) while that reset is still ahead.
        public func fillingMissingResets(from other: ClaudeLimits?, now: TimeInterval) -> ClaudeLimits {
            guard let other else { return self }
            var filled = self
            filled.fiveHour = Self.window(fiveHour, resetFrom: other.fiveHour, now: now)
            filled.sevenDay = Self.window(sevenDay, resetFrom: other.sevenDay, now: now)
            return filled
        }

        private static func window(_ window: QuotaWindow?, resetFrom donor: QuotaWindow?, now: TimeInterval) -> QuotaWindow? {
            guard let window, window.resetsAt == nil,
                  let donor, !donor.rolled, let reset = donor.resetsAt, reset > now else { return window }
            return QuotaWindow(used: window.used, lengthHours: window.lengthHours, resetsAt: reset)
        }
    }

    public static func parseClaudeStatusJSON(_ data: Data, now: TimeInterval) -> ClaudeLimits? {
        guard let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let rl = root["rate_limits"] as? [String: Any] else {
            return nil
        }
        let w5 = parseWindowDict(rl["five_hour"] as? [String: Any], defaultLengthHours: 5.0, now: now)
        let w7 = parseWindowDict(rl["seven_day"] as? [String: Any], defaultLengthHours: 168.0, now: now)
        var extraQuota: ModelQuotaLabel?
        let standardKeys: Set<String> = ["five_hour", "seven_day"]
        if let sonnet = parseWindowDict(rl["seven_day_sonnet"] as? [String: Any], defaultLengthHours: 168.0, now: now) {
            extraQuota = ModelQuotaLabel(name: "Sonnet", used: sonnet.used)
        } else {
            for key in rl.keys.sorted() where !standardKeys.contains(key) {
                if let extra = parseWindowDict(rl[key] as? [String: Any], defaultLengthHours: 168.0, now: now) {
                    let cleanName = key
                        .replacingOccurrences(of: "seven_day_", with: "")
                        .replacingOccurrences(of: "_", with: " ")
                        .capitalized
                    extraQuota = ModelQuotaLabel(name: cleanName, used: extra.used)
                    break
                }
            }
        }
        guard w5 != nil || w7 != nil else { return nil }
        return ClaudeLimits(fiveHour: w5, sevenDay: w7, extraQuota: extraQuota)
    }

    // MARK: - Claude `claude -p /usage` text

    /// Parses lines like:
    ///   Current session: 21% used · resets Dec 5 at 2:59am (America/New_York)
    ///   Current week (all models): 81% used · resets Dec 5 at 12:59am (America/New_York)
    ///   Current week (sonnet): 18% used · resets Dec 5 at 12:59am (America/New_York)
    ///   Current week (all models): 1% used · day 3 of 7 · resets Dec 19 at 11pm (America/New_York)
    public static func parseClaudeUsageOutput(_ text: String, now: TimeInterval) -> ClaudeLimits? {
        let pattern = #"(?m)^Current (session|week \([^)]*\)): (\d+)% used(?:[^\n]*? · resets (.+?) \((.+?)\))?"#
        guard let regex = try? NSRegularExpression(pattern: pattern) else { return nil }
        let nsText = text as NSString
        let matches = regex.matches(in: text, range: NSRange(location: 0, length: nsText.length))
        guard !matches.isEmpty else { return nil }

        var w5: QuotaWindow?
        var w7: QuotaWindow?
        var extraQuota: ModelQuotaLabel?

        for match in matches {
            let kind = nsText.substring(with: match.range(at: 1)).lowercased()
            let usedStr = nsText.substring(with: match.range(at: 2))
            guard let used = Double(usedStr) else { continue }
            var resetEpoch: TimeInterval?
            if match.range(at: 3).location != NSNotFound, match.range(at: 4).location != NSNotFound {
                let resetText = nsText.substring(with: match.range(at: 3))
                let tzName = nsText.substring(with: match.range(at: 4))
                resetEpoch = parseClaudeResetDate(resetText, timeZoneID: tzName, now: now)
            }
            if kind == "session" {
                w5 = QuotaWindow.normalized(used: used, lengthHours: 5.0, resetsAt: resetEpoch, now: now)
            } else if kind == "week (all models)" {
                w7 = QuotaWindow.normalized(used: used, lengthHours: 168.0, resetsAt: resetEpoch, now: now)
            } else if kind.hasPrefix("week ("), kind.hasSuffix(")") {
                let model = String(kind.dropFirst("week (".count).dropLast()).capitalized
                let w = QuotaWindow.normalized(used: used, lengthHours: 168.0, resetsAt: resetEpoch, now: now)
                extraQuota = ModelQuotaLabel(name: model, used: w.used)
            }
        }
        guard w5 != nil || w7 != nil else { return nil }
        return ClaudeLimits(fiveHour: w5, sevenDay: w7, extraQuota: extraQuota)
    }

    public static func parseClaudeResetDate(_ text: String, timeZoneID: String, now: TimeInterval) -> TimeInterval? {
        guard let tz = TimeZone(identifier: timeZoneID) else { return nil }
        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = tz
        let refDate = Date(timeIntervalSince1970: now)
        let year = cal.component(.year, from: refDate)

        var clock = text.trimmingCharacters(in: .whitespaces).uppercased()
        if !clock.contains(":") {
            clock = clock.replacingOccurrences(of: "AM", with: ":00AM")
                         .replacingOccurrences(of: "PM", with: ":00PM")
        }

        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = tz
        fmt.dateFormat = "yyyy MMM d 'AT' h:mma"
        guard var parsed = fmt.date(from: "\(year) \(clock)") else { return nil }
        if parsed.timeIntervalSince1970 < now - 180 * 86_400 {
            if let nextYear = cal.date(byAdding: .year, value: 1, to: parsed) {
                parsed = nextYear
            }
        }
        return parsed.timeIntervalSince1970
    }

    // MARK: - Codex rollout JSONL & live cache

    public struct CodexReading: Equatable, Sendable {
        public var timestamp: TimeInterval
        public var windows: [QuotaWindow]
        public var planType: String?
        public var limitReached: String?
    }

    public static func parseCodexCacheJSON(_ data: Data, now: TimeInterval) -> CodexReading? {
        guard let arr = try? JSONSerialization.jsonObject(with: data) as? [Any],
              arr.count == 2,
              let stamp = arr[0] as? String,
              let dict = arr[1] as? [String: Any],
              let ts = parseISOTimestamp(stamp) else {
            return nil
        }
        return parseCodexRateLimitsDict(dict, timestamp: ts, now: now)
    }

    public static func parseCodexRolloutData(_ data: Data, now: TimeInterval) -> [CodexReading] {
        guard let text = String(data: data, encoding: .utf8) else { return [] }
        var readings: [CodexReading] = []
        for line in text.split(separator: "\n") {
            guard line.contains("\"rate_limits\""),
                  let lineData = line.data(using: .utf8),
                  let obj = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any],
                  let rl = findNestedDict(in: obj, key: "rate_limits") else {
                continue
            }
            let ts = (obj["timestamp"] as? String).flatMap(parseISOTimestamp) ?? 0
            let reading = parseCodexRateLimitsDict(rl, timestamp: ts, now: now)
            // Current Codex builds log `rate_limits` with null windows on most turns. Such entries carry
            // no usage, so they must not count as a fresh reading (or override the plan type).
            if reading.windows.isEmpty && reading.limitReached == nil { continue }
            readings.append(reading)
        }
        return readings
    }

    public static func parseCodexAppServerReply(_ line: String, now: TimeInterval) -> CodexReading? {
        guard let data = line.data(using: .utf8),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let result = obj["result"] as? [String: Any],
              let live = result["rateLimits"] as? [String: Any] else {
            return nil
        }
        var normalized: [String: Any] = [:]
        if let p = live["primary"] as? [String: Any] {
            normalized["primary"] = [
                "used_percent": p["usedPercent"] as Any,
                "window_minutes": p["windowDurationMins"] as Any,
                "resets_at": p["resetsAt"] as Any,
            ]
        }
        if let s = live["secondary"] as? [String: Any] {
            normalized["secondary"] = [
                "used_percent": s["usedPercent"] as Any,
                "window_minutes": s["windowDurationMins"] as Any,
                "resets_at": s["resetsAt"] as Any,
            ]
        }
        normalized["plan_type"] = live["planType"]
        normalized["rate_limit_reached_type"] = live["rateLimitReachedType"]
        return parseCodexRateLimitsDict(normalized, timestamp: now, now: now)
    }

    private static func parseCodexRateLimitsDict(_ rl: [String: Any], timestamp: TimeInterval, now: TimeInterval) -> CodexReading {
        var windows: [QuotaWindow] = []
        for (key, defaultMins) in [("primary", 10_080.0), ("secondary", 300.0)] {
            if let period = rl[key] as? [String: Any] {
                let mins = numberValue(period["window_minutes"]) ?? defaultMins
                if let w = parseWindowDict(period, defaultLengthHours: mins / 60.0, now: now) {
                    windows.append(w)
                }
            }
        }
        return CodexReading(
            timestamp: timestamp,
            windows: windows,
            planType: rl["plan_type"] as? String,
            limitReached: rl["rate_limit_reached_type"] as? String
        )
    }

    // MARK: - Antigravity (`agy -p /quota` TSV)

    public struct AgyPoolReading: Equatable, Sendable {
        public var suffix: String      // "" or "-claude"
        public var subtitle: String    // "Gemini" or "Claude + GPT"
        public var windows: [QuotaWindow]
        public var isAuxiliary: Bool
    }

    public static func parseAgyQuotaTSV(_ text: String, now: TimeInterval) -> [AgyPoolReading] {
        let poolMap: [String: (suffix: String, subtitle: String, aux: Bool)] = [
            "Gemini Models": ("", "Gemini", false),
            "Claude and GPT models": ("-claude", "Claude + GPT", true),
        ]
        let windowLengths: [String: Double] = [
            "Weekly Limit Remaining": 168.0,
            "Five Hour Limit Remaining": 5.0,
        ]
        var buckets: [String: [QuotaWindow]] = [:]
        for rawLine in text.split(whereSeparator: \.isNewline) {
            let parts = rawLine.split(separator: "\t", omittingEmptySubsequences: false).map(String.init)
            guard parts.count == 4,
                  let pool = poolMap[parts[0]],
                  let lengthH = windowLengths[parts[1]] else {
                continue
            }
            let pctStr = parts[2].trimmingCharacters(in: .whitespaces).replacingOccurrences(of: "%", with: "")
            guard let remaining = Double(pctStr) else { continue }
            let reset = parseAgyEpoch(parts[3].trimmingCharacters(in: .whitespaces))
            let w = QuotaWindow.normalized(used: 100.0 - remaining, lengthHours: lengthH, resetsAt: reset, now: now)
            buckets[pool.suffix, default: []].append(w)
        }

        let orderedSpecs: [(String, String, Bool)] = [
            ("", "Gemini", false),
            ("-claude", "Claude + GPT", true),
        ]
        return orderedSpecs.compactMap { suffix, subtitle, aux in
            guard let ws = buckets[suffix], !ws.isEmpty else { return nil }
            return AgyPoolReading(suffix: suffix, subtitle: subtitle, windows: ws, isAuxiliary: aux)
        }
    }

    public static func parseAgyEpoch(_ text: String) -> TimeInterval? {
        guard let ts = parseISOTimestamp(text), ts > 0 else { return nil }
        return ts
    }

    // MARK: - Helpers

    public static func parseISOTimestamp(_ stamp: String) -> TimeInterval? {
        let bytes = Array(stamp.utf8)
        guard bytes.count >= 19,
              bytes[4] == 45, bytes[7] == 45,
              bytes[10] == 84,
              bytes[13] == 58, bytes[16] == 58 else {
            return nil
        }
        func digits(_ start: Int, _ count: Int) -> Int? {
            var v = 0
            for i in start..<(start + count) {
                let c = bytes[i]
                guard c >= 48, c <= 57 else { return nil }
                v = v * 10 + Int(c - 48)
            }
            return v
        }
        guard let year = digits(0, 4),
              let month = digits(5, 2), (1...12).contains(month),
              let day = digits(8, 2),
              let hour = digits(11, 2), (0...23).contains(hour),
              let minute = digits(14, 2), (0...59).contains(minute),
              let second = digits(17, 2), (0...59).contains(second) else {
            return nil
        }
        let isLeap = (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
        let maxDay: Int
        switch month {
        case 2: maxDay = isLeap ? 29 : 28
        case 4, 6, 9, 11: maxDay = 30
        default: maxDay = 31
        }
        guard (1...maxDay).contains(day) else { return nil }

        // Civil date to days since 1970-01-01 (Howard Hinnant's algorithm, pure UTC)
        let y = year - (month <= 2 ? 1 : 0)
        let era = (y >= 0 ? y : y - 399) / 400
        let yoe = y - era * 400
        let doy = (153 * (month + (month > 2 ? -3 : 9)) + 2) / 5 + day - 1
        let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy
        let days = era * 146_097 + doe - 719_468
        return TimeInterval(days * 86_400 + hour * 3_600 + minute * 60 + second)
    }

    private static func parseWindowDict(_ dict: [String: Any]?, defaultLengthHours: Double, now: TimeInterval) -> QuotaWindow? {
        guard let dict else { return nil }
        let used = ["used_percentage", "used_percent", "utilization"].compactMap { numberValue(dict[$0]) }.first
        guard let used else { return nil }
        let reset = numberValue(dict["resets_at"])
        return QuotaWindow.normalized(used: used, lengthHours: defaultLengthHours, resetsAt: reset, now: now)
    }

    private static func numberValue(_ any: Any?) -> Double? {
        if let d = any as? Double { return d }
        if let i = any as? Int { return Double(i) }
        if let n = any as? NSNumber { return n.doubleValue }
        return nil
    }

    private static func findNestedDict(in obj: Any, key: String) -> [String: Any]? {
        if let dict = obj as? [String: Any] {
            if let hit = dict[key] as? [String: Any] { return hit }
            for value in dict.values {
                if let hit = findNestedDict(in: value, key: key) { return hit }
            }
        } else if let arr = obj as? [Any] {
            for item in arr {
                if let hit = findNestedDict(in: item, key: key) { return hit }
            }
        }
        return nil
    }
}
