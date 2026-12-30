import 'package:flutter_test/flutter_test.dart';
import 'package:sahool_app/core/permissions/permissions.dart';
import 'package:sahool_app/features/documents/documents_routes.dart';
import 'package:sahool_app/features/fields/fields_routes.dart';
import 'package:sahool_app/features/master_data/master_data_routes.dart';

void main() {
  final create = fieldsFeature.routes.singleWhere(
    (r) => r.path == FieldsRoutes.create,
  );
  final docs = documentsFeature.routes.singleWhere(
    (r) => r.path == DocumentsRoutes.documents,
  );
  final master = masterDataFeature.routes.singleWhere(
    (r) => r.path == MasterDataRoutes.masterData,
  );

  for (final role in <String?>[
    ...AppRole.values.map((role) => role.name),
    'expert',
    'admin',
    'farmer',
    'platform_admin',
    'unknown',
    null,
  ]) {
    test('record read access is independent from write rights for $role', () {
      final structure = const {'owner', 'manager', 'admin'}.contains(role);
      final records =
          structure || const {'agronomist', 'expert'}.contains(role);
      final known = knownTenantRole(role);
      final readable = records || const {'worker', 'farmer', 'viewer'}.contains(role);
      expect(canCreateField(role), structure);
      expect(create.allows(known), structure);
      expect(canRegisterDocument(role), records);
      expect(docs.allows(known), readable);
      expect(canAddMasterData(role), records);
      expect(master.allows(known), readable);
    });
  }
}
