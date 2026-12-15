import AppKit
import HeadroomCore
import SwiftUI

struct FooterView: View {
    let model: HeadroomModel

    var body: some View {
        HStack(spacing: 4) {
            Button {
                model.copyBestSeatCommand()
            } label: {
                HStack(spacing: 6) {
                    if let banner = model.copiedBanner {
                        Image(systemName: "checkmark.circle.fill")
                            .font(.system(size: 11, weight: .semibold))
                            .foregroundStyle(Color(red: 0.23, green: 0.82, blue: 0.52))
                        Text(banner)
                            .font(.system(size: 12, weight: .medium))
                            .foregroundStyle(.primary)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    } else {
                        Text("Copy best account command (⌘C)")
                            .font(.system(size: 12))
                            .foregroundStyle(.primary.opacity(0.85))
                            .lineLimit(1)
                    }
                    Spacer(minLength: 0)
                }
                .frame(maxWidth: .infinity, minHeight: 26, alignment: .leading)
                .padding(.horizontal, 8)
                .contentShape(Rectangle())
            }
            .buttonStyle(FooterButtonStyle())
            .keyboardShortcut("c")
            .disabled(model.snapshot.bestAccount?.command == nil)

            if model.usedFallbackEnvironment {
                Label("Using fallback environment", systemImage: "exclamationmark.triangle")
                    .font(.system(size: 10))
                    .foregroundStyle(.tertiary)
                    .lineLimit(1)
                    .fixedSize()
                    .help("Your login shell did not answer in time, so thebees ran with a standard PATH. Retrying on the next refresh.")
            }

            Button {
                model.showingSettings.toggle()
            } label: {
                Image(systemName: "gearshape")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(model.showingSettings ? Color.accentColor : Color.secondary)
                    .frame(width: 26, height: 26)
            }
            .buttonStyle(FooterButtonStyle())
            .help("Settings")
            .accessibilityLabel("Settings")

            Button {
                NSApp.terminate(nil)
            } label: {
                Image(systemName: "power")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(.secondary)
                    .frame(width: 26, height: 26)
            }
            .buttonStyle(FooterButtonStyle())
            .help("Quit Headroom")
            .accessibilityLabel("Quit Headroom")
        }
        .padding(.horizontal, 6)
    }
}

private struct FooterButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        FooterButtonBody(configuration: configuration)
    }
}

private struct FooterButtonBody: View {
    let configuration: ButtonStyle.Configuration
    @State private var hovering = false

    var body: some View {
        configuration.label
            .background {
                RoundedRectangle(cornerRadius: 6)
                    .fill(.quaternary)
                    .opacity(configuration.isPressed ? 1 : hovering ? 0.8 : 0)
            }
            .onHover { hovering = $0 }
            .focusEffectDisabled()
    }
}
