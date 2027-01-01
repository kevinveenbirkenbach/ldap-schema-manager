#!/usr/bin/env python3
"""
manage_schema.py — Create or update OpenLDAP schema snippets under cn=schema,cn=config.

Usage example:

  ./manage_schema.py \
    -s ldapi:/// \
    -D "" \
    -W "" \
    -n nextcloud \
    -a "( 1.3.6.1.4.1.99999.1 NAME 'nextcloudQuota' DESC 'Quota for Nextcloud' EQUALITY integerMatch ORDERING integerOrderingMatch SYNTAX 1.3.6.1.4.1.1466.115.121.1.27 SINGLE-VALUE )" \
    -c "( 1.3.6.1.4.1.99999.2 NAME 'nextcloudUser' DESC 'Auxiliary class for Nextcloud attributes' AUXILIARY MAY ( nextcloudQuota ) )"
"""

import ldap
import ldap.modlist
import argparse
import re
import sys

ORDER = re.compile(rb'^\{\d+\}')
QUOTED_OR_BLANK = re.compile(rb"('[^']*')|\s+")
SCHEMA_NAME = re.compile(r'[A-Za-z0-9._-]+')
LEADING_OID = re.compile(r'\s*(?:\{\d+\}\s*)?\(\s*(\d+(?:\.\d+)+)(?=[\s)])')

def without_number(def_str: bytes) -> bytes:
    return ORDER.sub(b'', def_str.strip()).lstrip()

def normalize(def_str: bytes) -> bytes:
    """
    Drop the number the server puts in front of a value, collapse whitespace
    (Spaces, Newlines, Tabs) outside quoted strings to single spaces, strip
    leading/trailing whitespace, for reliable byte-wise comparisons.
    """
    return QUOTED_OR_BLANK.sub(lambda part: part.group(1) or b' ', without_number(def_str))

def extract_oid(ldif: str) -> str:
    match = LEADING_OID.match(ldif)
    return match.group(1) if match else ''

def replacement(attribute: str, stored: list, definition: bytes) -> list:
    """
    Args:
        stored: Values to replace, in the order of the server. They are deleted
            from the last to the first, because each deletion renumbers those behind it.
    """
    place = ORDER.match(stored[0])
    changes = [(ldap.MOD_DELETE, attribute, [value]) for value in reversed(stored)]
    changes.append((ldap.MOD_ADD, attribute, [(place.group() if place else b'') + without_number(definition)]))
    return changes

def password_of(args: argparse.Namespace) -> str:
    if not args.bind_pw_file:
        return args.bind_pw
    with open(args.bind_pw_file, encoding="utf-8") as f:
        return f.readline().rstrip('\r\n')

def bind(conn, server_uri: str, bind_dn: str, password: str) -> None:
    if not bind_dn and server_uri.startswith('ldapi:'):
        conn.sasl_external_bind_s()
    else:
        conn.simple_bind_s(bind_dn, password)

def main():
    parser = argparse.ArgumentParser(
        description='Create or update OpenLDAP schema entries under cn=config'
    )
    parser.add_argument(
        '-s', '--server-uri',
        default='ldapi:///',
        help='LDAP server URI (default: ldapi:///)'
    )
    parser.add_argument(
        '-D', '--bind-dn',
        default='',
        help='Bind DN (empty for SASL EXTERNAL over ldapi://)'
    )
    password = parser.add_mutually_exclusive_group()
    password.add_argument(
        '-W', '--bind-pw',
        default='',
        help='Bind password; other users of this machine may see it in the list of processes, prefer -y'
    )
    password.add_argument(
        '-y', '--bind-pw-file',
        help='File whose first line is the bind password (/dev/stdin for standard input)'
    )
    parser.add_argument(
        '-n', '--schema-name',
        required=True,
        help='Schema snippet name (e.g. nextcloud)'
    )
    parser.add_argument(
        '-a', '--attribute-type',
        action='append',
        default=[],
        help='AttributeType definition in LDIF syntax (can be given multiple times)'
    )
    parser.add_argument(
        '-c', '--object-class',
        action='append',
        default=[],
        help='ObjectClass definition in LDIF syntax (can be given multiple times)'
    )
    parser.add_argument(
        '--attrs-file',
        help='File containing AttributeType definitions, one per line'
    )
    parser.add_argument(
        '--objs-file',
        help='File containing ObjectClass definitions, one per line'
    )
    args = parser.parse_args()

    if not SCHEMA_NAME.fullmatch(args.schema_name):
        print(f"Schema name with other characters than letters, digits, '.', '_' and '-': {args.schema_name!r}", file=sys.stderr)
        sys.exit(1)

    try:
        bind_pw = password_of(args)
    except (OSError, UnicodeDecodeError) as e:
        print(f"Error reading password file: {e}", file=sys.stderr)
        sys.exit(1)
    if args.bind_dn and not bind_pw:
        print("A bind DN needs a password: without one the server may take the bind as anonymous.", file=sys.stderr)
        sys.exit(1)

    # Load definitions from files if given
    if args.attrs_file:
        try:
            with open(args.attrs_file, encoding="utf-8") as f:
                args.attribute_type.extend(
                    line.strip() for line in f if line.strip()
                )
        except Exception as e:
            print(f"Error reading attrs file: {e}", file=sys.stderr)
            sys.exit(1)
    if args.objs_file:
        try:
            with open(args.objs_file, encoding="utf-8") as f:
                args.object_class.extend(
                    line.strip() for line in f if line.strip()
                )
        except Exception as e:
            print(f"Error reading objs file: {e}", file=sys.stderr)
            sys.exit(1)

    if not args.attribute_type and not args.object_class:
        print("No attributeType or objectClass definitions provided.", file=sys.stderr)
        sys.exit(1)

    for definition in args.attribute_type + args.object_class:
        if not extract_oid(definition):
            print(f"No numeric OID in definition: {definition!r}", file=sys.stderr)
            sys.exit(1)

    # Connect & bind
    try:
        conn = ldap.initialize(args.server_uri)
        bind(conn, args.server_uri, args.bind_dn, bind_pw)
    except ldap.LDAPError as e:
        print(f"LDAP bind failed: {e}", file=sys.stderr)
        sys.exit(1)

    base_dn = 'cn=schema,cn=config'

    # Fetch existing schema entries
    try:
        entries = conn.search_s(
            base_dn,
            ldap.SCOPE_ONELEVEL,
            '(objectClass=olcSchemaConfig)',
            ['dn']
        )
    except ldap.LDAPError as e:
        print(f"Failed to search schema container: {e}", file=sys.stderr)
        sys.exit(1)
  
    # Determine existing indices and detect if schema snippet already exists
    idx_re = re.compile(r'\{(\d+)\}([^,]+)')
    indices = []
    existing_idx = None
    for dn, _ in entries:
        m = idx_re.search(dn)
        if not m:
            continue
        idx = int(m.group(1))
        name = m.group(2)  # snippet name before the comma
        indices.append(idx)
        if name.lower() == args.schema_name.lower():
            existing_idx = idx

    # Compute which index to use
    if existing_idx is not None:
        idx = existing_idx
        print(f"✔️  Using existing schema snippet {{{idx}}}{args.schema_name}")
    else:
        idx = max(indices) + 1 if indices else 0
        prefix = f'{{{idx}}}'
        new_dn = f"cn={prefix}{args.schema_name},{base_dn}"
        entry_attrs = {
            'objectClass': [b'top', b'olcSchemaConfig'],
            'cn': [f"{prefix}{args.schema_name}".encode()],
        }
        try:
            conn.add_s(new_dn, ldap.modlist.addModlist(entry_attrs))
        except ldap.LDAPError as e:
            print(f"Failed to create schema entry: {e}", file=sys.stderr)
            sys.exit(1)
        print(f"✅ Created new schema snippet: {new_dn}")

    # Final DN for modifications
    prefix = f'{{{idx}}}'
    schema_dn = f"cn={prefix}{args.schema_name},{base_dn}"

    # Add/update AttributeTypes
    for atdef in args.attribute_type:
        encoded = atdef.encode()

        try:
            result = conn.search_s(schema_dn, ldap.SCOPE_BASE,
                                   attrlist=['olcAttributeTypes'])
            existing = result[0][1].get('olcAttributeTypes', [])

            same = [v for v in existing if extract_oid(v.decode()) == extract_oid(atdef)]

            if any(normalize(v) == normalize(encoded) for v in same):
                print(f"✅ AttributeType already up to date: {atdef}")
            elif same:
                conn.modify_s(schema_dn, replacement('olcAttributeTypes', same, encoded))
                print(f"🔄 Replaced AttributeType: {atdef}")
            else:
                print(f"➕ AttributeType fehlt → ADD: {atdef}")
                conn.modify_s(schema_dn, [
                    (ldap.MOD_ADD, 'olcAttributeTypes', [without_number(encoded)])
                ])
                print(f"➕ Added AttributeType: {atdef}")


        except ldap.LDAPError as e:
            print(f"❌ LDAP error for AttributeType '{atdef}': {e}", file=sys.stderr)
            sys.exit(1)

    # Add/update ObjectClasses
    for ocdef in args.object_class:
        encoded = ocdef.encode()
        try:
            result = conn.search_s(schema_dn, ldap.SCOPE_BASE,
                                attrlist=['olcObjectClasses'])
            existing = result[0][1].get('olcObjectClasses', [])
            norm_existing = [normalize(v) for v in existing]
            norm_encoded = normalize(encoded)

            if norm_encoded in norm_existing:
                print(f"✅ ObjectClass already up to date: {ocdef}")
                continue

            elif any(extract_oid(oc.decode()) == extract_oid(ocdef) for oc in existing):
                print("⚠️ ObjectClass with same OID exists, replacing...")
                to_delete = [oc for oc in existing if extract_oid(oc.decode()) == extract_oid(ocdef)]
                conn.modify_s(schema_dn, replacement('olcObjectClasses', to_delete, encoded))
                print(f"🔄 Replaced ObjectClass: {ocdef}")

            else:
                conn.modify_s(schema_dn, [
                    (ldap.MOD_ADD, 'olcObjectClasses', [without_number(encoded)])
                ])
                print(f"➕ Added ObjectClass: {ocdef}")
        except ldap.LDAPError as e:
            print(f"❌  LDAP error for ObjectClass '{ocdef}': {e}", file=sys.stderr)
            sys.exit(3)


    conn.unbind_s()

if __name__ == '__main__':
    main()
