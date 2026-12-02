import Foundation
import Security

/// GitHub bookmark-vault PAT storage.
///
/// The token has write access to the private bookmark repository, so it lives
/// in the Keychain (this device only, excluded from backups) instead of the
/// plaintext UserDefaults plist. A legacy UserDefaults value is migrated on
/// first read. If the Keychain is unavailable (e.g. unsigned simulator
/// builds) the value stays in UserDefaults so sync keeps working.
enum GitHubCredentialStore {
    static let legacyDefaultsKey = "gh_bookmark_pat"
    private static let service = "com.instagramdigest.direct.github"
    private static let account = "bookmark_pat"

    /// Current PAT ("" when unset). Keychain wins; a legacy value is migrated.
    static func pat() -> String {
        if let stored = keychainRead(), !stored.isEmpty {
            return stored
        }
        let legacy = (UserDefaults.standard.string(forKey: legacyDefaultsKey) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        if !legacy.isEmpty, keychainWrite(legacy) {
            UserDefaults.standard.removeObject(forKey: legacyDefaultsKey)
        }
        return legacy
    }

    /// Stores (or clears, for an empty value) the PAT.
    static func setPAT(_ value: String) {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            keychainDelete()
            UserDefaults.standard.removeObject(forKey: legacyDefaultsKey)
            return
        }
        if keychainWrite(trimmed) {
            UserDefaults.standard.removeObject(forKey: legacyDefaultsKey)
        } else {
            // Keychain unavailable: never leave an older Keychain token
            // shadowing the value the user just entered.
            keychainDelete()
            UserDefaults.standard.set(trimmed, forKey: legacyDefaultsKey)
        }
    }

    // MARK: - Keychain primitives

    private static func baseQuery() -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
        ]
    }

    private static func keychainRead() -> String? {
        var query = baseQuery()
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: AnyObject?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }

    @discardableResult
    private static func keychainWrite(_ value: String) -> Bool {
        let data = Data(value.utf8)
        let update: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
        ]
        let status = SecItemUpdate(baseQuery() as CFDictionary, update as CFDictionary)
        if status == errSecSuccess { return true }
        guard status == errSecItemNotFound else { return false }
        var add = baseQuery()
        add.merge(update) { _, new in new }
        return SecItemAdd(add as CFDictionary, nil) == errSecSuccess
    }

    private static func keychainDelete() {
        SecItemDelete(baseQuery() as CFDictionary)
    }
}
