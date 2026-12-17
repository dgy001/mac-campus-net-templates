function main(config) {
  const BACKUP_PROXY = 'QW standby (local)';
  const RELAY_PROXY = 'QW relay (local)';
  const PREFIX = 'QW auto / ';

  config.proxies = (config.proxies || []).filter(
    p => p && p.name !== BACKUP_PROXY && p.name !== RELAY_PROXY
  );
  config.proxies.push(
    { name: BACKUP_PROXY, type: 'http', server: '127.0.0.1', port: 3131 },
    { name: RELAY_PROXY, type: 'http', server: '127.0.0.1', port: 3132 }
  );

  if (config.dns && typeof config.dns === 'object') {
    const filterHosts = [
      '*.relay.example.com',
      '*.relay.example.cn',
      '*.relay.example.net',
      '*.campus.example.edu',
      '*.campus-internal.example.edu',
    ];
    const existingFilter = Array.isArray(config.dns['fake-ip-filter'])
      ? config.dns['fake-ip-filter']
      : [];
    const filterSet = new Set(existingFilter);
    for (const h of filterHosts) {
      if (!filterSet.has(h)) {
        existingFilter.push(h);
        filterSet.add(h);
      }
    }
    config.dns['fake-ip-filter'] = existingFilter;

    const policy = Object.assign({}, config.dns['nameserver-policy'] || {});
    const campusDns = ['10.0.0.53', '10.0.0.54', '223.5.5.5', 'system'];
    for (const domain of ['+.relay.example.com', '+.relay.example.cn', '+.relay.example.net', '+.campus.example.edu', '+.campus-internal.example.edu']) {
      if (!(domain in policy)) policy[domain] = campusDns;
    }
    config.dns['nameserver-policy'] = policy;
  }

  config['proxy-groups'] = (config['proxy-groups'] || []).filter(
    g => g && typeof g.name === 'string' && !g.name.startsWith(PREFIX)
  );
  const groupByName = new Map();
  for (const g of config['proxy-groups']) {
    groupByName.set(g.name, g);
  }

  const rejectGroups = new Set();
  const directFirstGroups = new Set();
  for (const [name, g] of groupByName.entries()) {
    const members = Array.isArray(g.proxies) ? g.proxies : [];
    const isReject =
      /阻断|广告|reject/i.test(name) ||
      (members.length > 0 && members.every(m => m === 'REJECT' || m === 'REJECT-DROP'));
    if (isReject || members[0] === 'REJECT' || members[0] === 'REJECT-DROP') {
      rejectGroups.add(name);
    } else if (members[0] === 'DIRECT') {
      directFirstGroups.add(name);
    }
  }

  const wrapped = new Set();
  let needCnGroup = false;
  config.rules = (config.rules || []).map(rule => {
    if (typeof rule !== 'string') return rule;
    const parts = rule.split(',');
    if (parts.length < 2) return rule;
    const i = parts[parts.length - 1] === 'no-resolve' ? parts.length - 2 : parts.length - 1;
    if (i < 1) return rule;
    const target = parts[i];
    if (parts[0] === 'GEOIP' && parts[1] === 'CN' && (target === 'DIRECT' || target === PREFIX + 'CN')) {
      parts[i] = PREFIX + 'CN';
      needCnGroup = true;
      return parts.join(',');
    }
    if (target.startsWith(PREFIX)) {
      const orig = target.slice(PREFIX.length);
      if (orig === 'CN') {
        needCnGroup = true;
      } else if (groupByName.has(orig) && !rejectGroups.has(orig)) {
        wrapped.add(orig);
      }
      return rule;
    }
    if (groupByName.has(target) && !rejectGroups.has(target)) {
      parts[i] = PREFIX + target;
      wrapped.add(target);
      return parts.join(',');
    }
    return rule;
  });

  const prependRules = [
    'DOMAIN-SUFFIX,relay.example.com,DIRECT',
    'DOMAIN-SUFFIX,relay.example.cn,DIRECT',
    'DOMAIN-SUFFIX,relay.example.net,DIRECT',
    'DOMAIN-SUFFIX,campus.example.edu,DIRECT',
    'DOMAIN-SUFFIX,campus-internal.example.edu,DIRECT',
    'DOMAIN-SUFFIX,docs.example.edu,DIRECT',
    'DOMAIN-SUFFIX,dingtalk.com,DIRECT',
    'DOMAIN-SUFFIX,dingtalkapps.com,DIRECT',
    'DOMAIN-SUFFIX,aliyuncs.com,DIRECT',
    'DOMAIN-SUFFIX,aliyun.com,DIRECT',
    'DOMAIN-SUFFIX,alicloudapi.com,DIRECT',
    'DOMAIN-SUFFIX,alibabadns.com,DIRECT',
    'DOMAIN-SUFFIX,alicdn.com,DIRECT',
    'DOMAIN-SUFFIX,kunlunaq.com,DIRECT',
    'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
    'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve',
    'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
    'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
  ];
  const existingRules = new Set(config.rules);
  const toPrepend = prependRules.filter(r => !existingRules.has(r));
  if (toPrepend.length > 0) {
    config.rules = toPrepend.concat(config.rules);
  }

  if (needCnGroup) {
    config['proxy-groups'].push({
      name: PREFIX + 'CN',
      type: 'select',
      proxies: ['DIRECT', RELAY_PROXY, BACKUP_PROXY],
    });
  }
  for (const target of wrapped) {
    const proxies = directFirstGroups.has(target)
      ? [target, RELAY_PROXY, BACKUP_PROXY]
      : [target, BACKUP_PROXY];
    config['proxy-groups'].push({
      name: PREFIX + target,
      type: 'select',
      proxies,
    });
  }

  return config;
}
