// Fixed-rate loopback probe. Include scheduling delay in request latency.
package main

import (
 "encoding/json"
 "net/http"
 "os"
 "strconv"
 "sync"
 "time"
 "io"
 "fmt"
)

type sample struct { Scheduled int64; Latency float64; Status int; Valid bool }
func main(){
 port,_:=strconv.Atoi(os.Args[1]); path:=os.Args[2]; n,_:=strconv.Atoi(os.Args[3])
 start:=time.Now(); out:=make([]sample,n)
 client:=http.Client{Timeout:3*time.Second,Transport:&http.Transport{MaxIdleConnsPerHost:256}}
 var wg sync.WaitGroup
 for i:=0;i<n;i++{
  t:=start.Add(time.Duration(i)*500*time.Microsecond); time.Sleep(time.Until(t))
  wg.Add(1);go func(i int,t time.Time){defer wg.Done()
   resp,err:=client.Get(fmt.Sprintf("http://127.0.0.1:%d/health",port)); code:=0;valid:=false
   if err==nil{code=resp.StatusCode;b,e:=io.ReadAll(resp.Body);resp.Body.Close();valid=e==nil && code==200 && string(b)=="{\"status\":\"UP\",\"reasons\":[]}"}
   out[i]=sample{t.UnixMicro(),float64(time.Since(t).Microseconds())/1000,code,valid}
  }(i,t)
 };wg.Wait()
 f,e:=os.Create(path);if e!=nil{panic(e)};defer f.Close();enc:=json.NewEncoder(f)
 for _,s:=range out{if e:=enc.Encode(s);e!=nil{panic(e)}}
}
