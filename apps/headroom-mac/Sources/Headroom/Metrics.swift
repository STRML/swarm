import AppKit

enum Metrics {
    static let panelWidth: CGFloat = 472
    static let headerHeight: CGFloat = 82
    static let footerHeight: CGFloat = 34
    static let separatorHeight: CGFloat = 1
    static let columnHeaderHeight: CGFloat = 24
    static let rowHeight: CGFloat = 36
    static let rowSpacing: CGFloat = 2
    static let groupDividerHeight: CGFloat = 9
    static let bodyVerticalPadding: CGFloat = 6
    static let minContentHeight: CGFloat = 140
    static let maxHeightFraction: CGFloat = 0.72
    static let statusItemGap: CGFloat = 4
    static let screenMargin: CGFloat = 8
    static let cornerRadius: CGFloat = 12
    static let settingsMinHeight: CGFloat = 446
    static let speedSectionHeaderHeight: CGFloat = 28
    static let speedColumnHeaderHeight: CGFloat = 16
    static let speedRowHeight: CGFloat = 26
    static let speedRowSpacing: CGFloat = 2
    static let speedDetailHeaderHeight: CGFloat = 20
    static let speedDetailRowHeight: CGFloat = 17
    static let speedDetailContextHeight: CGFloat = 18
    /// How often open views re-read the clock for ages and reset countdowns.
    static let clockTickSeconds: TimeInterval = 30

    static var chromeHeight: CGFloat {
        headerHeight + footerHeight + 2 * separatorHeight
    }

    static func contentHeight(
        seatCount: Int,
        groupCount: Int,
        showingSettings: Bool,
        speedRowCount: Int = 0,
        expandedSpeedDailyRows: Int = 0,
        expandedSpeedHasContext: Bool = false
    ) -> CGFloat {
        let matrix: CGFloat
        if seatCount == 0 && speedRowCount > 0 {
            matrix = 0
        } else {
            let rows = max(1, seatCount)
            let dividers = max(0, groupCount - 1)
            matrix = columnHeaderHeight
                + 2 * bodyVerticalPadding
                + CGFloat(rows) * rowHeight
                + CGFloat(max(0, rows - 1)) * rowSpacing
                + CGFloat(dividers) * groupDividerHeight
        }

        let speedHeight: CGFloat
        if speedRowCount > 0 {
            var h = separatorHeight + 2
                + speedSectionHeaderHeight
                + speedColumnHeaderHeight
                + CGFloat(speedRowCount) * speedRowHeight
                + CGFloat(max(0, speedRowCount - 1)) * speedRowSpacing
                + bodyVerticalPadding
            if expandedSpeedDailyRows > 0 {
                h += speedDetailHeaderHeight
                    + CGFloat(expandedSpeedDailyRows) * speedDetailRowHeight
                    + CGFloat(expandedSpeedDailyRows) * 4
                    + (expandedSpeedHasContext ? speedDetailContextHeight + 4 : 0)
                    + 16
            }
            speedHeight = h
        } else {
            speedHeight = 0
        }

        let combined = matrix + speedHeight
        let target = showingSettings ? max(combined, settingsMinHeight) : combined
        return max(minContentHeight, target)
    }

    static func panelHeight(
        seatCount: Int,
        groupCount: Int,
        showingSettings: Bool,
        speedRowCount: Int = 0,
        expandedSpeedDailyRows: Int = 0,
        expandedSpeedHasContext: Bool = false,
        maxHeight: CGFloat
    ) -> CGFloat {
        let maxContent = max(minContentHeight, maxHeight - chromeHeight)
        let content = min(
            contentHeight(
                seatCount: seatCount,
                groupCount: groupCount,
                showingSettings: showingSettings,
                speedRowCount: speedRowCount,
                expandedSpeedDailyRows: expandedSpeedDailyRows,
                expandedSpeedHasContext: expandedSpeedHasContext
            ),
            maxContent
        )
        return chromeHeight + content
    }
}
