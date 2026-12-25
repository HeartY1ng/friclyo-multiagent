"""检查会话规则、环境和模型发现；只使用本例生成的假 CLI。"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
from unittest import mock
from agy_support import AgyCase, FIXTURES, BIN
from frclyo import config, isolation, models, worker


class AgySettingsModelsTests(AgyCase):
    def fake_cli(self):
        # 输出来自提供的实测模型表，混有说明行，避免测试只镜像解析器。
        path = self.script('fake-agy', 'import sys\nprint("1.5.18" if "--version" in sys.argv else '+repr((FIXTURES/'models.txt').read_text())+')\n')
        self.cfg_path.write_text(json.dumps({'agy':{'path':str(path)}}))
        return path

    def test_settings_cover_secrets_and_siblings_without_denying_round(self):
        run = self.root/'交付/T/r1'
        run.mkdir(parents=True)
        siblings=[self.root/'交付/T/r2',self.root/'交付/U/r1',self.root/'配置',self.root/'运行时/控制',self.root/'控制']
        for path in siblings: path.mkdir(parents=True,exist_ok=True)
        sensitive=self.base/'alternate-secret'
        settings=isolation.agy_settings(self.root,run,[str(sensitive)],str(self.home))
        self.assertEqual(settings['permissions']['allow'],[])
        self.assertEqual(settings['permissions']['ask'],[])
        deny=settings['permissions']['deny']
        for path in isolation.secret_paths(str(self.home),[str(sensitive)])+[str(self.root/'配置'),str(self.root/'账本.jsonl'),str(self.root/'运行时/控制')]:
            for action in ('read_file','view_file'):
                self.assertIn(f'{action}({path})',deny)
                self.assertIn(f'{action}({path}/**)',deny)
        for path in [self.root/'账本.jsonl',self.root/'运行时',self.root/'配置',self.root/'交付/T/r2',self.root/'交付/U']:
            self.assertIn(f'write_file({path})',deny)
        for path in [self.root,self.root/'交付',run.parent,run]:
            self.assertNotIn(f'write_file({path})',deny)
        self.assertIn('.gemini',isolation.SECRET_NAMES)
        self.assertEqual(json.loads(json.dumps(settings)),settings)

    def test_settings_reject_linked_or_outside_round(self):
        for run in (self.root/'elsewhere/T/r1',self.root/'交付/T'):
            with self.assertRaises(ValueError): isolation.agy_settings(self.root,run)
        (self.root/'交付').symlink_to(self.base)
        with self.assertRaises(ValueError): isolation.agy_settings(self.root,self.root/'交付/T/r1')

    def test_environment_preserves_home_and_function_settings(self):
        source={'HOME':'/fixture/home','PATH':'/bin','GEMINI_API_KEY':'fake','abcSecret':'fake','token_value':'fake',
                'HTTPS_PROXY':'fake','all_proxy':'fake','NO_PROXY':'fake','AGY_FEATURE':'on','XDG_CONFIG_HOME':'/fixture/config'}
        env=worker.agy_environment(source)
        # 只去掉密钥类变量；代理三种写法都保留给 agy 连自家接口。
        self.assertEqual(env,{'HOME':'/fixture/home','PATH':'/bin','HTTPS_PROXY':'fake','all_proxy':'fake','NO_PROXY':'fake',
                              'AGY_FEATURE':'on','XDG_CONFIG_HOME':'/fixture/config'})
        self.assertEqual(source['GEMINI_API_KEY'],'fake')

    def test_config_path_defaults_and_validation(self):
        self.assertEqual(config.load()['agy'],{'path':''})
        for value in (False,[],{'path':None},{'path':'bad\npath'}):
            self.cfg_path.write_text(json.dumps({'agy':value}))
            with self.assertRaises(ValueError): config.load()

    def test_path_order_and_no_fallback_for_bad_explicit_path(self):
        fake=self.fake_cli()
        with mock.patch.object(models.shutil,'which',return_value='/fixture/path-agy') as which:
            self.assertEqual(models.agy_path(),str(fake))
            which.assert_not_called()
        self.cfg_path.write_text('{}')
        with mock.patch.object(models.shutil,'which',return_value=str(fake)):
            self.assertEqual(models.agy_path(),str(fake))
        installed=self.home/'.gemini/bin/agy'
        installed.parent.mkdir(parents=True)
        installed.write_bytes(fake.read_bytes());installed.chmod(0o700)
        with mock.patch.object(models.shutil,'which',return_value=None):
            self.assertEqual(models.agy_path(),str(installed))
            self.assertIsNone(models.agy_path({'agy':{'path':str(self.base/'missing')}}))

    def test_catalog_version_discover_and_record(self):
        self.fake_cli()
        self.assertEqual(models.cli_version('agy'),'1.5.18')
        catalog=models.agy_catalog()
        self.assertEqual(len(catalog),20)
        self.assertIn('claude-opus-5-5-high',catalog)
        self.assertEqual(models.dispatch_catalog('agy',config.load()),catalog)
        with mock.patch.object(models.shutil,'which',return_value=None):
            found=models.discover()
        self.assertEqual(len(found),20)
        self.assertTrue(all(row['worker']=='agy' for row in found))
        models.record('agy','gemini-4-neon-low','1.5.18','ok','离线假记录')
        self.assertEqual(models.availability('agy','gemini-4-neon-low','1.5.18'),'ok')

    def test_empty_or_failed_catalog_is_unreadable(self):
        self.fake_cli()
        for result in (subprocess.CompletedProcess([],0,'Fetching available models...\n'),subprocess.CompletedProcess([],1,'')):
            with mock.patch.object(models.subprocess,'run',return_value=result):
                with self.assertRaises(ValueError): models.agy_catalog()
        with mock.patch.object(models,'agy_path',return_value=None),mock.patch.object(models.shutil,'which',return_value=None):
            self.assertEqual(models.discover(),[])

    def test_doctor_reports_agy_but_auto_pool_excludes_it(self):
        self.fake_cli()
        loader=importlib.machinery.SourceFileLoader('agy_test_aw',str(BIN/'aw'))
        spec=importlib.util.spec_from_loader(loader.name,loader)
        aw=importlib.util.module_from_spec(spec);loader.exec_module(aw)
        with mock.patch.object(aw.shutil,'which',return_value=None),contextlib.redirect_stdout(io.StringIO()) as out:
            found=aw.tools_report()
            self.assertEqual(aw.model_inventory(),[])
            self.assertEqual(len(aw.model_inventory(include_agy=True)),20)
        self.assertEqual(found['agy'],'1.5.18')
        self.assertIn('agy 可列模型：20',out.getvalue())
