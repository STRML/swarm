import HeadroomCore
import SwiftUI

struct HeadroomRootView: View {
    let model: HeadroomModel

    var body: some View {
        VStack(spacing: 0) {
            HeaderView(model: model)
                .frame(height: Metrics.headerHeight)
            Separator()
            MatrixView(model: model)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .overlay {
                    if model.showingSettings {
                        SettingsSheetView(model: model)
                    }
                }
            Separator()
            FooterView(model: model)
                .frame(height: Metrics.footerHeight)
        }
        .frame(width: Metrics.panelWidth)
        .frame(maxHeight: .infinity, alignment: .top)
        .overlay {
            RoundedRectangle(cornerRadius: Metrics.cornerRadius)
                .strokeBorder(Color.primary.opacity(0.14), lineWidth: 1)
        }
        .transaction { $0.animation = nil }
    }
}

struct Separator: View {
    var body: some View {
        Rectangle()
            .fill(.separator)
            .frame(height: Metrics.separatorHeight)
    }
}
