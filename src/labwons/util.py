from labwons.deco import classproperty

from bs4 import BeautifulSoup
from datetime import datetime, time, timedelta, timezone
from json import JSONDecoder
from pandas import DataFrame, Series
from pykrx.stock import get_nearest_business_day_in_a_week
from time import sleep
from typing import Dict, Union, List
from urllib.request import urlopen

import numpy as np
import pandas as pd
import pprint, warnings, json, re, requests
warnings.filterwarnings("ignore")


class DATETIME:

    @classmethod
    def pause(cls, sec:int):
        sleep(sec)
        return

    @classmethod
    def CLOCK(cls) -> datetime:
        return datetime.now(timezone(timedelta(hours=9)))
    
    @classmethod
    def DATE(cls):
        return cls.CLOCK().date()

    @classmethod
    def TIME(cls) -> time:
        return cls.CLOCK().time()
    
    @classproperty
    def TODAY(cls) -> str:
        return cls.CLOCK().strftime("%Y%m%d")
    
    @classproperty
    def TRADING(cls) -> str:
        if not hasattr(cls, '__td__'):
            try:
                setattr(cls, '__td__', get_nearest_business_day_in_a_week())
            except (IndexError, Exception):
                return None
        return getattr(cls, '__td__')

    @TRADING.setter
    def TRADING(cls, date:str):
        setattr(cls, '__td__', date)

    @classproperty
    def WISE(cls) -> str:
        if not hasattr(cls, '__wi__'):
            try:
                date = re.compile(r"var\s+dt\s*=\s*'(\d{8})'") \
                    .search(requests.get('https://www.wiseindex.com/Index/Index#/G1010.0.Components').text) \
                    .group(1)
                setattr(cls, '__wi__', date)
            except (IndexError, Exception):
                return None
        return getattr(cls, '__wi__')

    @WISE.setter
    def WISE(cls, date:str):
      setattr(cls, '__wi__', date)


class DataDictionary(dict):
    """
    데이터 저장 Dictionary
    built-in: dict의 확장으로 저장 요소에 대해 attribute 접근 방식을 허용
    기본 제공 Alias (별칭): dD, dDict

    사용 예시)
        myData = DataDictionary(name='LABWONS', age=34, division='Market Data Team')
        print(myData.name, myData['name'], myData.name == myData['name'])

        /* ----------------------------------------------------------------------------------------
        | 결과
        -------------------------------------------------------------------------------------------
        | LABWONS LABWONS True
        ---------------------------------------------------------------------------------------- */
    """
    def __init__(self, data=None, **kwargs):
        super().__init__()
        self._methods = {}

        data = data or {}
        data.update(kwargs)
        for key, value in data.items():
            self.__setattr__(key, value)

    def __getattr__(self, attr):
        if attr in self:
            return self[attr]
        if attr in self._methods:
            return self._methods[attr]
        return super().__getattribute__(attr)

    def __setattr__(self, attr, value):
        if attr.startswith("_"):
            return super().__setattr__(attr, value)
        if callable(value) and not value in [int, float, str, datetime]:
            self._methods[attr] = value
        elif isinstance(value, dict):
            self[attr] = DataDictionary(**value)
        else:
            self[attr] = value

    def __str__(self):
        return pprint.pformat(dict(self))


class DataProcessing:

    @classmethod
    def krw2currency(cls, krw: int) -> Union[str, float]:
        """
        KRW (원화) 입력 시 화폐 표기 법으로 변환(자동 계산)
        @krw 단위는 원 일 것
        """
        if pd.isna(krw) or np.isnan(krw):
            return np.nan
        if krw >= 1e+12:
            krw /= 1e+8
            currency = f'{int(krw // 10000)}조'
            if int(krw % 10000):
                currency += f' {int(krw % 10000)}억'
            return currency

        if krw >= 1e+10:
            krw /= 1e+4
            currency = f'{int(krw // 10000)}억'
            return currency

        if krw >= 1e+8:
            krw /= 1e+4
            currency = f'{int(krw // 10000)}억'
            if int(krw % 10000):
                currency += f' {int(krw % 10000)}만'
            return currency
        return f'{int(krw // 10000)}만'

    @classmethod
    def str2num(cls, src: str) -> Union[int, float]:
        if isinstance(src, float):
            return src
        if src is None:
            return np.nan
        src = "".join([char for char in src if char.isdigit() or char == "."])
        if not src or src == ".":
            return np.nan
        if "." in src:
            return float(src)
        return int(src)

    @classmethod
    def deleteKeysFromString(cls, string:str, *keys) -> str:
        for key in keys:
            string = string.replace(key, '')
        return string

    @classmethod
    def delKeys(cls, string:str, *keys) -> str:
        return cls.deleteKeysFromString(string=string, *keys)

    @classmethod
    def typeCast(cls, value):
        value = str(value).lower().replace(",", "")
        if value in ['separate', 'consolidated']:
            return value
        if "n" in value:
            return np.nan
        if not any([char.isdigit() for char in value]):
            return np.nan
        return float(value) if "." in value or "-" in value else int(value)

    @classmethod
    def profitGrowth(cls, profit: Series, debug: bool = False) -> List:
        prev = profit.values[0]
        if -1 <= prev <= 1:
            prev = np.nan
        value, label = [], []
        for curr in profit.iloc[1:]:
            if -1 <= curr <= 1:
                curr = np.nan
            if prev is None or pd.isna(prev) or pd.isna(curr) or np.isnan(prev) or np.isnan(curr):
                value.append(np.nan)
                label.append(np.nan)
            elif prev < 0 <= curr:
                value.append(np.nan)
                label.append("흑자 전환")
            elif curr < 0 <= prev:
                value.append(np.nan)
                label.append("적자 전환")
            else:
                value.append(100 * (curr - prev) / abs(prev))
                label.append(np.nan)
            prev = curr
        values = Series(value)
        average = values.mean() if len(values.dropna()) >= 2 else np.nan
        if debug:
            print(values)
            print(average)
        return [value[-1], label[-1], average]


class multiframes(DataFrame):

    __mem__ = {}
    def __init__(self, frames:Dict[str, DataFrame]):
        base = list(frames.values())[0]
        self.__mem__ = frames.copy()
        super().__init__(data=base.values, index=base.index, columns=base.columns)
        return

    def __getattr__(self, item):
        if item in self.__mem__:
            return self.__mem__[item]
        return super().__getattr__(name=item)


class _web(object):

    def req(self, url:str):
        attr = f"_req_{url}_"
        if not hasattr(self, attr):
            req = requests.get(url, verify=False)
            if not req.status_code == 200:
                raise ConnectionError
            self.__setattr__(attr, req)
        return self.__getattribute__(attr)

    def html(self, url:str, parser:str="") -> BeautifulSoup:
        attr = f"_html_{url}_"
        if not hasattr(self, attr):
            parser = parser if parser else 'xml' if url.endswith('.xml') else 'lxml'
            self.__setattr__(attr, BeautifulSoup(self.req(url).text, parser))
        return self.__getattribute__(attr)

    def list(self, url:str, encoding:str='utf-8', displayed_only:bool=False) -> list:
        attr = f"_list_{url}_"
        if not hasattr(self, attr):
            encoding = "euc-kr" if "naver" in url else encoding
            self.__setattr__(attr, pd.read_html(io=url, header=0, encoding=encoding, displayed_only=displayed_only))
        return self.__getattribute__(attr)

    def json(self, url:str) -> JSONDecoder:
        attr = f"_json_{url}_"
        if not hasattr(self, attr):
            data = json.loads(urlopen(url=url).read().decode('utf-8-sig', 'replace').replace(" ", "").replace("\t", ""))
            self.__setattr__(attr, data)
        return self.__getattribute__(attr)

    def data(self, url:str, key:str=""):
        if url.endswith('.json'):
            return DataFrame(self.json(url)[key] if key else self.json(url))
        elif url.endswith('.csv'):
            return pd.read_csv(url, encoding='utf-8')
        elif url.endswith('.pkl'):
            return pd.read_pickle(url)
        else:
            raise KeyError(f"Unknown data type: {url}")

# Alias
dD = DD = dDict = DataDictionary
dP = DP = dProc = DataProcessing
web = _web()


if __name__ == "__main__":
    # print(DP.krw2currency(21234659857382)) # 21조 2346억
    # print(DP.krw2currency( 1234659857382)) #  1조 2346억
    # print(DP.krw2currency(  234659857382)) #      2346억
    # print(DP.krw2currency(   34659857382)) #       346억
    # print(DP.krw2currency(    4659857382)) #
    # print(DP.krw2currency(     659857382)) #
    # print(DP.krw2currency(      59857382)) #
    # print(DP.krw2currency(       9857382)) #
    # print(DP.krw2currency(        857382)) #

    print(DATETIME.TRADING)
    DATETIME.TRADING = '20250903'
    print(DATETIME.TRADING)