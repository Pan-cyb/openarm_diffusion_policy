// Quest-side unprivileged loopback receiver. One response per host request.
package main

import (
	"bytes"
	"encoding/binary"
	"fmt"
	"io"
	"os"
	"syscall"
	"time"
)

var order = binary.BigEndian

type packet struct {
	stamp int64
	data []byte
}

func run() error {
	fd, err := syscall.Socket(syscall.AF_INET, syscall.SOCK_DGRAM|syscall.SOCK_NONBLOCK, 0)
	if err != nil { return err }
	defer syscall.Close(fd)
	if err = syscall.SetsockoptInt(fd, syscall.SOL_SOCKET, syscall.SO_TIMESTAMPNS, 1); err != nil { return err }
	if err = syscall.Bind(fd, &syscall.SockaddrInet4{Port:5006, Addr:[4]byte{127,0,0,1}}); err != nil { return err }
	// A lost ADB shell must not leave an orphan occupying the transmitter's port.
	timer := time.AfterFunc(5*time.Second, func(){ os.Exit(2) })
	defer timer.Stop()
	buf, oob := make([]byte,8192), make([]byte,syscall.CmsgSpace(16))
	var seq [8]byte
	peer := -1
	for {
		if _,err = io.ReadFull(os.Stdin,seq[:]); err != nil { return err }
		timer.Reset(5*time.Second)
		rows := []packet{}
		for {
			n,on,flags,addr,e := syscall.Recvmsg(fd,buf,oob,syscall.MSG_DONTWAIT)
			if e == syscall.EAGAIN { break }
			if e == syscall.EINTR { continue }
			if e != nil { return e }
			sender,ok := addr.(*syscall.SockaddrInet4)
			if !ok || sender.Addr != [4]byte{127,0,0,1} { return fmt.Errorf("unexpected UDP source") }
			if peer < 0 { peer=sender.Port }
			if sender.Port != peer || len(rows)>=64 || n==0 || flags&(syscall.MSG_TRUNC|syscall.MSG_CTRUNC)!=0 { return fmt.Errorf("sender changed or invalid backlog") }
			msgs,e := syscall.ParseSocketControlMessage(oob[:on])
			if e!=nil { return e }
			var stamp int64
			for _,m:=range msgs {
				if m.Header.Level==syscall.SOL_SOCKET && m.Header.Type==syscall.SO_TIMESTAMPNS && len(m.Data)==16 {
					stamp=int64(binary.LittleEndian.Uint64(m.Data))*1e9+int64(binary.LittleEndian.Uint64(m.Data[8:]))
				}
			}
			if stamp<=0 { return fmt.Errorf("no UDP kernel timestamp") }
			rows=append(rows,packet{stamp,append([]byte(nil),buf[:n]...)})
		}
		var out bytes.Buffer
		out.WriteString("OAU1")
		out.Write(seq[:])
		binary.Write(&out,order,uint16(len(rows)))
		now:=time.Now().UnixNano()
		for _,r:=range rows {
			if now<r.stamp { return fmt.Errorf("device clock discontinuity") }
			binary.Write(&out,order,uint64(now-r.stamp))
			binary.Write(&out,order,uint16(len(r.data)))
			out.Write(r.data)
		}
		if _,err=out.WriteTo(os.Stdout); err!=nil { return err }
	}
}
func main() {
	if err:=run(); err!=nil && err!=io.EOF { fmt.Fprintln(os.Stderr,err); os.Exit(1) }
}
