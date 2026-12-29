// SAHOOL — lib/permissions.dart
// تطبيق الأدوار (RBAC) في تطبيق الموبايل، موازٍ لـfrontend/src/lib/permissions.ts.
// مصدر واحد للحقيقة: الدور يُقرأ من الجلسة (AuthService). fail-closed: الدور
// المجهول يُعامَل كـviewer (أقلّ صلاحيّة) لا كمالك.
import 'package:sahool_app/services/auth_service.dart';

enum AppRole { owner, manager, agronomist, worker, viewer }

// تطبيع الأسماء القديمة/المرادفة لأدوار النظام الخمسة المعتمدة (يطابق الواجهة).
const Map<String, AppRole> _roleAliases = {
  'owner': AppRole.owner,
  'admin': AppRole.owner,
  'manager': AppRole.manager,
  'agronomist': AppRole.agronomist,
  'expert': AppRole.agronomist,
  'worker': AppRole.worker,
  'farmer': AppRole.worker,
  'viewer': AppRole.viewer,
};

// A viewer is a tenant role. Unknown, missing and platform-wide roles do
// not inherit tenant reads merely because other UI defaults to viewer.
AppRole? knownTenantRole(String? role) => _roleAliases[role?.toLowerCase()];

AppRole normalizeRole(String? role) => knownTenantRole(role) ?? AppRole.viewer;

/// صلاحيّة التعديل (إضافة/تسجيل/تغيير حالة…). viewer قراءة فقط؛ غيره يعدّل في نطاقه.
bool canMutate(String? role) => normalizeRole(role) != AppRole.viewer;

/// إدارة الأجهزة والمخزون ونحوها للمالك والمدير.
bool canManage(String? role) {
  final r = normalizeRole(role);
  return r == AppRole.owner || r == AppRole.manager;
}

/// يقرأ كل زر ومساره المباشر مجموعة الأدوار نفسها.
/// إنشاء الحقل يختلف عن تسجيل ملاحظة أو نشاط في حقل موجود.
const fieldCreationRoles = {AppRole.owner, AppRole.manager};
const recordReadingRoles = {
  AppRole.owner,
  AppRole.manager,
  AppRole.agronomist,
  AppRole.worker,
  AppRole.viewer,
};
const documentRegistrationRoles = {...fieldCreationRoles, AppRole.agronomist};
const masterDataEntryRoles = {...fieldCreationRoles, AppRole.agronomist};

bool canCreateField(String? role) =>
    fieldCreationRoles.contains(normalizeRole(role));

bool canRegisterDocument(String? role) =>
    documentRegistrationRoles.contains(normalizeRole(role));

bool canAddMasterData(String? role) =>
    masterDataEntryRoles.contains(normalizeRole(role));

/// الدور الحاليّ من الجلسة (مصدر واحد للحقيقة).
String? currentRole() => AuthService.instance.userRole;
